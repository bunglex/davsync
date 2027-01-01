import traceback
from contextlib import contextmanager

import frappe
import phonenumbers
from frappe.core.doctype.file.utils import get_content_hash
from frappe.utils import add_to_date, cstr, now_datetime, validate_email_address
from frappe.utils.background_jobs import is_job_enqueued
from frappe.utils.password import get_decrypted_password

from davsync.carddav import address_usage, policy, vcard
from davsync.carddav.adapter import get_adapter
from davsync.carddav.client import CardDAVClient, CardDAVError, checked_downloads, index_listing
from davsync.carddav.names import normalize_person, person_key
from davsync.phone import normalize_phone
from davsync.settings import default_country, phone_region, sync_due

SAVEPOINT = "carddav_pull"
RUN_SAVEPOINT = "carddav_run"
COUNTS = ("created", "adopted", "updated", "pushed", "archived", "organizations", "skipped", "failed")
LONG_JOBS = ("sync", "initial-import", "push-all")
MASS_ARCHIVE_COUNT = 20
MASS_ARCHIVE_SHARE = 0.3
PENDING_SLACK_SECONDS = 2
ROLE_LOCALPARTS = (
	"rechnung",
	"buchhaltung",
	"invoice",
	"invoices",
	"billing",
	"accounting",
	"info",
	"office",
	"kontakt",
	"contact",
	"mail",
)
UPDATED_ADDRESS_FIELDS = ("address_line2", "state", "country", "carddav_type")
ADDRESS_TYPES = {"home": "Personal", "work": "Office"}
NO_NAME = "-"
PHOTO_PREFIX = "carddav-photo-"
# These are distinct postal labels, even when the Country link is identical.
UK_NATIONS = {name.lower(): name for name in ("England", "Wales", "Scotland", "Northern Ireland")}
COUNTRY_ALIASES = {
	"deutschland": "Germany",
	"österreich": "Austria",
	"schweiz": "Switzerland",
	"niederlande": "Netherlands",
	"belgien": "Belgium",
	"dänemark": "Denmark",
	"frankreich": "France",
	"italien": "Italy",
	"spanien": "Spain",
	"polen": "Poland",
	"schweden": "Sweden",
	"vereinigtes königreich": "United Kingdom",
	"großbritannien": "United Kingdom",
	"usa": "United States",
	"vereinigte staaten": "United States",
}


@contextmanager
def pull_flags(initial):
	flags = frappe.flags
	previous = flags.in_carddav_pull, flags.in_carddav_import, flags.carddav_cache
	flags.in_carddav_pull = True
	flags.in_carddav_import = bool(initial or previous[1])
	flags.carddav_cache = previous[2] if previous[2] is not None else {}
	try:
		yield
	finally:
		flags.in_carddav_pull, flags.in_carddav_import, flags.carddav_cache = previous


def run_cache():
	return frappe.flags.carddav_cache if frappe.flags.carddav_cache is not None else {}


def local_inventory(account, key, managed):
	"""Keep original links and review IDs. Never collapse two local owners of a path."""
	known, reviews = {}, {}
	for row in frappe.get_all(
		"Contact", filters={"carddav_account": account, "carddav_href": ("is", "set")},
		fields=["name", "carddav_href", "carddav_uid", "carddav_etag", "archived", "exclude_from_address_book"],
	):
		path = key(row.carddav_href)
		if path in known:
			raise CardDAVError("Ambiguous stored contact path")
		known[path] = row
	if managed:
		for row in frappe.get_all(
			policy.REVIEW, filters=dict(account=account, status="Pending"),
			fields=["name", "resource", "remote_uid", "reason", "contact_name", "modified", "snapshot"],
		):
			path = key(row.resource)
			contact = known.get(path)
			if (path in reviews or (contact and contact.carddav_uid != row.remote_uid)
					or (contact.name if contact else "") != (row.contact_name or "")):
				raise CardDAVError("Ambiguous stored review path")
			reviews[path] = row
		uids = {row.carddav_uid for row in known.values()} | {row.remote_uid for row in reviews.values()}
		if len(uids) != len(known.keys() | reviews.keys()) or not all(uids):
			raise CardDAVError("Ambiguous stored contact UID")
	return known, reviews


def check_identities(cards, known, reviews, absent):
	"""Check all downloaded identities before applying any updates or absences."""
	locations = {row.carddav_uid: path for path, row in known.items()}
	locations.update({row.remote_uid: path for path, row in reviews.items()})
	seen = set()
	for path, card in cards:
		previous = locations.get(card.uid)
		if card.kind == "group" and (previous or path in known or path in reviews):
			raise CardDAVError("Group conflicts with a stored contact identity")
		if (card.uid in seen or (path in known and known[path].carddav_uid != card.uid)
				or (path in reviews and reviews[path].remote_uid != card.uid)
				or (previous and previous != path and previous not in absent)):
			raise CardDAVError("Ambiguous remote contact identity")
		seen.add(card.uid)


def reviewed_moves(client, account, known, reviews, listed, absent, cards):
	"""Confirm later relocations once per batch, without replacing the delta checkpoint."""
	from davsync.carddav import push, write_intent

	deletions = {row.remote_uid: path for path, row in reviews.items() if row.reason == "Remote deletion"}
	moves = {
		deletions[card.uid] for path, card in cards.items()
		if card.uid in deletions and path != deletions[card.uid]
	}
	if not moves:
		return set()
	if write_intent.has_unresolved(account):
		raise CardDAVError("Unresolved contact write")
	book = push.verified_inventory(client)
	if ((moves | absent) & book.keys()
			or any(path not in book or book[path][1] != tag for path, (_, tag) in listed.items())
			or any(book[path][3].raw != card.raw for path, card in cards.items())):
		raise CardDAVError("Inconsistent relocation evidence")
	check_identities(((path, item[3]) for path, item in book.items()), known, reviews, moves | absent)
	for path in sorted(moves):
		previous = reviews[path]
		if path not in known:
			raise CardDAVError("Missing reviewed contact")
		row = frappe.get_doc(policy.REVIEW, previous.name, for_update=True)
		doc = frappe.get_doc("Contact", known[path].name, for_update=True)
		if (row.account != account or row.status != "Pending" or row.reason != "Remote deletion"
				or row.modified != previous.modified or row.snapshot != previous.snapshot
				or row.remote_uid != previous.remote_uid or row.contact_name != doc.name
				or row.resource != previous.resource or row.etag or row.remote_hash
				or doc.carddav_href != known[path].carddav_href or doc.carddav_etag != known[path].carddav_etag
				or doc.carddav_account != account or doc.carddav_uid != row.remote_uid
				or row.decision or row.reviewer or policy.snapshot(doc) != row.snapshot
				or row.changes != policy.review_details({"frappe": policy.local_values(doc)})):
			raise CardDAVError("Deletion review changed during reconciliation")
	return moves


def pull(account: str, initial: bool = False) -> dict:
	client = CardDAVClient(account)
	old_token = frappe.db.get_value("CardDAV Account", account, "sync_token")
	changed, deleted, new_token, full = client.sync(None if initial else old_token or None)
	key = client.member_key
	listed, gone = index_listing(key, changed, deleted)
	managed = policy.enabled(account)
	known, reviews = local_inventory(account, key, managed)
	counts = dict.fromkeys(COUNTS, 0)
	confirmed = set()

	def present(old, incoming):
		path = key(old)
		return path != key(incoming) and (path in listed or not (full or path in gone or path in confirmed))

	if full:
		gone.update(path for path, row in reviews.items()
			if row.reason in ("Possible duplicate", "Inactive contact") and path not in listed)
	todo = {
		path: item for path, item in listed.items()
		if path in reviews or path not in known or known[path].carddav_etag != item[1]
	}
	counts["skipped"] += len(changed) - len(todo)
	notes = []
	with pull_flags(initial):
		paths = [href for href, _ in todo.values()]
		downloads = client.multiget(paths) if paths else []
		try:
			cards = checked_downloads(key, todo, downloads)
			if managed:
				from davsync.carddav import push

				absent = (known.keys() | reviews.keys()) - listed.keys() if full else gone
				identities = {key(h): push.verified_card(text, allow_group=True) for h, _, text in cards}
				confirmed = reviewed_moves(client, account, known, reviews, listed, absent, identities)
				check_identities(identities.items(), known, reviews, absent | confirmed)
		except CardDAVError:
			counts["failed"] += 1
			notes.append(frappe._("Incomplete address book response. Retrying this batch."))
			cards = []
		for href, etag, text in cards:
			counts[pull_one(account, href, etag, text, initial, present)] += 1
		if full and (managed or not initial) and not counts["failed"]:
			missing = {path for path, row in known.items() if path not in listed and not row.archived}
			if is_mass_archive(len(missing), sum(1 for row in known.values() if not row.archived)):
				notes.append(
					frappe._("Full listing would archive {0} contacts — skipped.").format(len(missing))
				)
			else:
				gone |= missing
		# A failed download may be the new location of a supposedly deleted contact.
		if not counts["failed"] and not notes:
			for path in gone:
				counts["archived"] += archive_href(account, path, known.get(path), reviews.get(path), key, managed)
	if counts["failed"]:
		notes.append(failure_note(counts["failed"]))
	values = {"last_error": " ".join(notes)}
	if not notes:
		values.update(sync_token=new_token, last_sync=now_datetime())
	frappe.db.set_value("CardDAV Account", account, values)
	return counts


def is_mass_archive(missing, linked):
	return missing > MASS_ARCHIVE_COUNT and missing > MASS_ARCHIVE_SHARE * linked


def enabled_accounts():
	return frappe.get_all("CardDAV Account", filters={"enabled": 1}, pluck="name", order_by="creation asc")


def job_running(account, actions=LONG_JOBS):
	return any(is_job_enqueued(f"carddav-{action}-{account}") for action in actions)


def pull_all() -> None:
	from davsync.carddav import push

	if not sync_due("contacts"):
		return
	for account in enabled_accounts():
		if job_running(account):
			continue
		pulled = run_pull(account)
		frappe.db.commit()
		if pulled:
			push.push_pending(account)


def run_pull(account, initial=False):
	from davsync.carddav.write_intent import account_operation

	with account_operation(account):
		return _run_pull(account, initial)


def _run_pull(account, initial=False):
	frappe.db.savepoint(RUN_SAVEPOINT)
	try:
		counts = pull(account, initial)
	except Exception as exc:
		frappe.db.rollback(save_point=RUN_SAVEPOINT)
		record_error(account, exc)
		return False
	summary = result_summary(counts)
	if initial:
		summary += " " + frappe._("Check the possible duplicates report.")
	frappe.db.set_value("CardDAV Account", account, "last_result", summary)
	# An incomplete pull also holds the scheduled outbound scan for this account.
	return not frappe.db.get_value("CardDAV Account", account, "last_error")


def record_error(account, exc):
	frappe.log_error(
		title="CardDAV sync failed",
		message=failure_trace(exc),
		reference_doctype="CardDAV Account",
		reference_name=account,
	)
	message = f"{type(exc).__name__}: {exc}"
	secret = get_decrypted_password("CardDAV Account", account, "app_password", raise_exception=False)
	if secret:
		message = message.replace(secret, "***")
	frappe.db.set_value("CardDAV Account", account, "last_error", message[:500])


def result_summary(counts):
	return frappe._(
		"Created {0}, adopted {1}, updated {2}, sent {3}, archived {4}, organizations {5}, skipped {6}, failed {7}."
	).format(*(counts[key] for key in COUNTS))


def failure_note(failed):
	return frappe._("{0} vCards could not be synced; see Error Log.").format(failed) if failed else ""


def pull_one(account, href, etag, text, initial, present=None):
	uid = href
	frappe.db.savepoint(SAVEPOINT)
	try:
		card = vcard.parse(text)
		uid = card.uid or href
		outcome = apply_card(account, href, etag, card, initial, present)[1]
	except Exception as exc:
		frappe.db.rollback(save_point=SAVEPOINT)
		frappe.clear_messages()
		frappe.log_error(
			title=f"CardDAV sync failed: {uid}",
			message=failure_trace(exc),
			reference_doctype="CardDAV Account",
			reference_name=account,
		)
		return "failed"
	frappe.db.release_savepoint(SAVEPOINT)
	return outcome


def failure_trace(exc):
	frames = traceback.extract_tb(exc.__traceback__)
	return "\n".join([type(exc).__name__, *(f"{f.filename}:{f.lineno} in {f.name}" for f in frames)])


def apply_card(account, href, etag, card, initial, present=None, *, separate=False):
	from davsync.carddav import push

	if card.kind == "group":
		return None, "skipped"
	vcard.plain_card(card)
	managed = policy.enabled(account)
	if managed:
		if not card.uid or not etag:
			frappe.throw(frappe._("A contact UID and ETag are required for reviewed sync."))
		if frappe.db.exists(
			"Contact", {"carddav_account": account, "carddav_href": href, "carddav_uid": ["!=", card.uid]}
		):
			frappe.throw(frappe._("CardDAV resource identity changed. Check the address book."))
	card.uid = card.uid or href
	adapter = get_adapter()
	name = frappe.db.get_value("Contact", {"carddav_account": account, "carddav_uid": card.uid})
	if not name and vcard.is_company(card) and not managed:
		handled = adapter.company_card(card)
		if handled is not None:
			return handled
	if name and present and is_duplicate(name, href, present):
		frappe.log_error(
			title=f"CardDAV duplicate UID: {card.uid}",
			message=f"{href} skipped",
			reference_doctype="CardDAV Account",
			reference_name=account,
		)
		return name, "skipped"
	if managed and name:
		return policy.incoming(account, name, href, etag, card)
	if name and frappe.db.exists("Contact", {"name": name, "exclude_from_address_book": 1}):
		return name, "skipped"
	if name and frappe.db.get_value("Contact", name, "archived"):
		return name, "skipped"
	if name and has_pending_push(name) and push.can_push(account):
		push.push_contact(account, name)
		return name, "pushed"
	if name:
		doc = frappe.get_doc("Contact", name)
		authoritative = True
		fill_contact(doc, card, adapter.contact_link(card), authoritative)
		outcome = "updated"
	else:
		if excluded_by_email(account, policy.email_card(card) if managed else card):
			return None, "skipped"
		link = adapter.contact_link(card)
		if managed:
			if not separate and policy.possible_duplicate(account, href, etag, card, link):
				return None, "skipped"
			card = policy.email_card(card, strict=True)
		else:
			name = adoptable_by_email(account, card) or adoptable_by_name(card, link)
		doc = frappe.get_doc("Contact", name) if name else frappe.new_doc("Contact")
		if name:
			adapter.on_adopt(doc)
		authoritative = False
		fill_contact(doc, card, link, authoritative)
		outcome = "adopted" if name else "created"
	doc.update(
		{
			"carddav_account": account,
			"carddav_uid": card.uid,
			"carddav_href": href,
			"carddav_etag": etag,
			"carddav_raw": card.raw,
		}
	)
	save_contact(doc, card, authoritative)
	if outcome == "created":
		if managed:
			policy.select_single(doc.name)
		doc.db_set("owner", frappe.db.get_value("CardDAV Account", account, "owner_user"))
	if outcome == "adopted":
		frappe.db.set_value("Contact", doc.name, "carddav_synced_at", None, update_modified=False)
	else:
		mark_synced(doc.name)
	return doc.name, outcome


def mark_synced(contact):
	frappe.db.set_value("Contact", contact, "carddav_synced_at", now_datetime(), update_modified=False)


def is_duplicate(name, href, present):
	row = frappe.db.get_value("Contact", name, ["carddav_href", "carddav_etag"], as_dict=True)
	return bool(row.carddav_href and row.carddav_etag and present(row.carddav_href, href))


def has_pending_push(contact):
	row = frappe.db.get_value("Contact", contact, ["modified", "carddav_synced_at"], as_dict=True)
	return is_pending(row.modified, row.carddav_synced_at)


def is_pending(modified, synced_at):
	return not synced_at or modified > add_to_date(synced_at, seconds=PENDING_SLACK_SECONDS)


def save_contact(doc, card, authoritative):
	if doc.is_new():
		doc.insert(ignore_permissions=True)
	else:
		doc.save(ignore_permissions=True)
	sync_addresses("Contact", doc.name, doc.full_name or doc.name, card.addresses, authoritative)
	set_photo(doc, card, authoritative)


def contacts_by_email(card):
	for address, _label in card.emails:
		names = frappe.get_all(
			"Contact Email",
			filters={"email_id": cstr(address).strip().lower(), "parenttype": "Contact"},
			pluck="parent",
			order_by="creation, idx",
		)
		yield from dict.fromkeys(names)


def is_reachable(row, name, owner):
	return row.owner == owner or get_adapter().is_shared(name)


def excluded_by_email(account, card):
	owner = frappe.db.get_value("CardDAV Account", account, "owner_user")
	for name in contacts_by_email(card):
		row = frappe.db.get_value("Contact", name, ["exclude_from_address_book", "owner"], as_dict=True)
		if row.exclude_from_address_book and is_reachable(row, name, owner):
			return True
	return False


def adoptable_by_email(account, card):
	owner = frappe.db.get_value("CardDAV Account", account, "owner_user")
	for name in contacts_by_email(card):
		if is_adoptable(name, owner):
			return name
	return None


def is_adoptable(name, owner):
	row = frappe.db.get_value(
		"Contact",
		name,
		["carddav_account", "archived", "exclude_from_address_book", "owner"],
		as_dict=True,
	)
	if row.archived or row.exclude_from_address_book or row.carddav_account:
		return False
	return is_reachable(row, name, owner)


def adoptable_by_name(card, link):
	matches = name_candidates(card, link)
	return matches[0] if len(matches) == 1 else None


def name_candidates(card, link):
	key = person_key(card.given, card.family)
	link_doctype = get_adapter().link_doctype
	if not (link and link_doctype) or not key:
		return []
	linked = frappe.get_all(
		"Dynamic Link",
		filters={"parenttype": "Contact", "link_doctype": link_doctype, "link_name": link},
		pluck="parent",
	)
	contacts = frappe.get_all(
		"Contact",
		filters={
			"name": ("in", linked or [""]),
			"carddav_account": ("is", "not set"),
			"carddav_uid": ("is", "not set"),
			"archived": 0,
			"exclude_from_address_book": 0,
		},
		fields=["name", "first_name", "last_name"],
	)
	return [
		c.name for c in contacts if person_key(c.first_name, c.last_name) == key and not is_role_contact(c)
	]


def is_role_contact(contact):
	emails = frappe.get_all(
		"Contact Email", filters={"parent": contact.name, "parenttype": "Contact"}, pluck="email_id"
	)
	if not any(cstr(e).partition("@")[0].lower() in ROLE_LOCALPARTS for e in emails):
		return False
	names = {normalize_person(contact.first_name), normalize_person(contact.last_name)} - {""}
	return not names or bool(names & set(ROLE_LOCALPARTS))


def fill_contact(doc, card, link, authoritative):
	if card.given or card.family:
		doc.first_name, doc.last_name = card.given, card.family
	elif doc.is_new() or authoritative:
		doc.first_name, doc.last_name = fallback_name(card), ""
	for field, value in (
		("salutation", salutation(card.prefix)),
		("name_suffix", card.suffix),
		("designation", card.title),
		("birthday", card.birthday),
		("notes", card.note),
	):
		if value or authoritative:
			doc.set(field, value or None)
	link_doctype = get_adapter().link_doctype
	linked = bool(link_doctype) and any(row.link_doctype == link_doctype for row in doc.links)
	if not linked and link:
		doc.append("links", {"link_doctype": link_doctype, "link_name": link})
	elif not linked:
		doc.company_name = card.org or (None if authoritative else doc.company_name)
	set_emails(doc, card.emails, authoritative)
	set_phones(doc, card.phones, authoritative)


def fallback_name(card):
	if card.fn and card.fn != NO_NAME:
		return card.fn
	return card.org or next((e.partition("@")[0] for e, _label in card.emails if e), "") or NO_NAME


def salutation(prefix):
	prefix = cstr(prefix).strip()
	if not prefix:
		return None
	if not frappe.db.exists("Salutation", prefix):
		frappe.get_doc({"doctype": "Salutation", "salutation": prefix}).insert(ignore_permissions=True)
	return prefix


def email_of(row):
	return cstr(row.email_id).strip().lower()


def set_emails(doc, emails, authoritative):
	wanted = {}
	for address, label in emails:
		address = validate_email_address(cstr(address).strip().lower())
		if address:
			wanted.setdefault(address, label)
	if authoritative:
		keep = get_adapter().keep_email
		doc.set("email_ids", [row for row in doc.email_ids if keep(row) or email_of(row) in wanted])
	rows = {email_of(row): row for row in doc.email_ids}
	for address, label in wanted.items():
		row = rows.get(address) or doc.append("email_ids", {"email_id": address})
		row.carddav_type = label
	primary = next((r for r in doc.email_ids if r.is_primary), None) or next(
		(r for r in doc.email_ids if email_of(r) in wanted), None
	)
	for row in doc.email_ids:
		row.is_primary = int(row is (primary or doc.email_ids[0]))


def normalized_phone(raw):
	region = phone_region()
	try:
		number = phonenumbers.parse(raw, region)
	except phonenumbers.NumberParseException:
		return None
	if number.extension:
		return None
	try:
		return normalize_phone(raw, region)
	except frappe.ValidationError:
		frappe.clear_last_message()
		return None


def set_phones(doc, phones, authoritative):
	wanted, unparsed = [], []
	for raw, label in phones:
		raw = cstr(raw).strip()
		if not raw:
			continue
		phone = normalized_phone(raw)
		if phone is None:
			unparsed.append(raw)
		elif phone not in {p for p, _l in wanted}:
			wanted.append((phone, label))
	if authoritative:
		numbers = {p for p, _l in wanted}
		doc.set("phone_nos", [row for row in doc.phone_nos if phone_key(row) in numbers])
		doc.phone_unparsed = "\n".join(unparsed) or None
	else:
		lines = cstr(doc.phone_unparsed).splitlines()
		doc.phone_unparsed = "\n".join(lines + [u for u in unparsed if u not in lines]) or None
	existing = {phone_key(row): row for row in doc.phone_nos}
	for phone, label in wanted:
		row = existing.get(phone) or doc.append("phone_nos", {"phone": phone})
		row.carddav_type = label
	for flag, mobile in (("is_primary_mobile_no", True), ("is_primary_phone", False)):
		if any(row.get(flag) for row in doc.phone_nos):
			continue
		row = next((r for r in doc.phone_nos if is_mobile(r.carddav_type) == mobile), None)
		if row:
			row.set(flag, 1)


def phone_key(row):
	return normalized_phone(row.phone) or row.phone


def is_mobile(label):
	return bool({"cell", "iphone"} & set(cstr(label).split(",")))


def address_fields(address):
	street = cstr(address.get("street")).strip().split("\n")
	return {
		"address_line1": street[0].strip(),
		"address_line2": ", ".join(s.strip() for s in street[1:] if s.strip()) or None,
		"city": cstr(address.get("city")).strip(),
		"state": cstr(address.get("region")).strip() or None,
		"pincode": cstr(address.get("postcode")).strip() or None,
		"country": country_for(address.get("country")),
	}


def has_content(fields):
	return any(v for k, v in fields.items() if k != "country")


def protected_address(address, doctype, name, *, moving=False):
	# The legacy importer has no review snapshot. Lock the location before checking its uses.
	old = frappe.get_doc("Address", address, for_update=True)
	# Unshared work addresses are normal vCard imports in this mode.
	if (
		old.disabled
		or old.is_primary_address
		or old.is_shipping_address
		or old.address_type in ("Billing", "Shipping")
	):
		return True
	_, protected = address_usage.inspect_links(address, doctype, name, moving=moving)
	return protected


def update_address(row, values, doctype, name):
	values = {k: vcard.no_markup(v) for k, v in values.items()}
	changed = {k: values[k] for k in UPDATED_ADDRESS_FIELDS if (row.get(k) or None) != (values[k] or None)}
	if changed:
		if protected_address(row.name, doctype, name):
			frappe.throw(frappe._("Cannot update a shared or historical address during import."))
		frappe.db.set_value("Address", row.name, changed)


def address_key(fields):
	return tuple(cstr(fields.get(k)).strip().lower() for k in ("address_line1", "city", "pincode"))


def location_key(fields):
	# Distinguish flats sharing a street and postcode. Ignore casing and extra spacing.
	return tuple(
		" ".join(cstr(fields.get(key)).casefold().split())
		for key in ("address_line1", "address_line2", "city", "state", "pincode", "country")
	)


def address_type(label):
	from davsync.carddav.address_review import slot

	return ADDRESS_TYPES.get(slot(label), "Other")


def insert_address(doctype, name, title, fields, label):
	return frappe.get_doc(
		{
			"doctype": "Address",
			"address_title": title,
			"address_type": address_type(label),
			"carddav_type": label,
			**fields,
			# None lets Frappe fill a user default even for an unrecognised country.
			"country": fields["country"] or "",
			"links": [{"link_doctype": doctype, "link_name": name}],
		}
	).insert(ignore_permissions=True, ignore_mandatory=True)


def sync_addresses(doctype, name, title, addresses, authoritative):
	linked = address_usage.linked_addresses(doctype, name)
	existing = frappe.get_all(
		"Address",
		filters={"name": ("in", linked or [""]), "disabled": 0},
		fields=["name", "address_type", "address_line1", "city", "pincode", *UPDATED_ADDRESS_FIELDS],
	)
	existing = [row for row in existing if row.address_type not in ("Billing", "Shipping")]
	# A new/adopted card may carry several distinct flats at the same building.
	key_for = address_key if authoritative else location_key
	keys = {key_for(row): row for row in existing}
	wanted = set()
	for address in addresses:
		fields = address_fields(address)
		if not has_content(fields):
			continue
		key = key_for(fields)
		wanted.add(key)
		label = cstr(address.get("type"))
		if key in keys:
			if authoritative and keys[key]:
				update_address(keys[key], {**fields, "carddav_type": label}, doctype, name)
			continue
		insert_address(doctype, name, title, fields, label)
		keys[key] = None
	if not authoritative:
		return
	for row in existing:
		if address_key(row) in wanted:
			continue
		# Legacy automatic sync does not move Contact.address or record a reviewed move.
		# Never retire a selected address or silently accept a destructive shared edit.
		if protected_address(row.name, doctype, name, moving=True) or (
			doctype == "Contact"
			and frappe.db.get_value("Contact", name, "address", for_update=True) == row.name
		):
			frappe.throw(frappe._("Reconcile this selected or shared address in Frappe before importing."))
		frappe.db.set_value("Address", row.name, "disabled", 1)


def countries():
	cache = run_cache()
	if "countries" not in cache:
		lookup = {}
		for row in frappe.get_all("Country", fields=["name", "code"]):
			for key in (row.name, row.code, frappe._(row.name, lang="de")):
				lookup.setdefault(cstr(key).strip().lower(), row.name)
		for alias, name in COUNTRY_ALIASES.items():
			if name in lookup.values():
				lookup[alias] = name
		if "United Kingdom" in lookup.values():
			for nation in UK_NATIONS:
				# Respect an explicitly configured Country on a customised site.
				lookup.setdefault(nation, "United Kingdom")
		cache["countries"] = lookup
	return cache["countries"]


def country_for(text):
	# Fall back only on omission, never on a failed lookup.
	text = cstr(text).strip() or cstr(default_country()).strip()
	return countries().get(text.lower()) if text else None


def uk_nation(text):
	nation = UK_NATIONS.get(cstr(text).strip().lower())
	return nation if nation and country_for(nation) == "United Kingdom" else None


def photo_file(doc):
	if not doc.image:
		return None
	return frappe.db.get_value(
		"File",
		{
			"file_url": doc.image,
			"attached_to_doctype": "Contact",
			"attached_to_name": doc.name,
			"file_name": ("like", f"{PHOTO_PREFIX}%"),
		},
		["name", "content_hash"],
		as_dict=True,
	)


def set_photo(doc, card, authoritative):
	if not card.photo and not authoritative:
		return
	current = photo_file(doc)
	if not card.photo and not current:
		return
	digest = get_content_hash(card.photo) if card.photo else None
	if digest and current and current.content_hash == digest:
		return
	if current:
		frappe.delete_doc("File", current.name, ignore_permissions=True)
	url = None
	if card.photo:
		url = (
			frappe.get_doc(
				{
					"doctype": "File",
					"file_name": f"{PHOTO_PREFIX}{frappe.scrub(doc.name)}.{card.photo_type or 'jpg'}",
					"attached_to_doctype": "Contact",
					"attached_to_name": doc.name,
					"attached_to_field": "image",
					"content": card.photo,
					"is_private": 1,
				}
			)
			.insert(ignore_permissions=True)
			.file_url
		)
	if url != doc.image:
		doc.db_set("image", url)


def archive_href(account, path, linked, review, key, managed):
	# A UID may already have moved during this batch. Match by the locked
	# Contact ID and validated path, not the database's href collation.
	if linked:
		doc = frappe.get_doc("Contact", linked.name, for_update=True)
		if doc.carddav_account != account or doc.carddav_uid != linked.carddav_uid:
			raise CardDAVError("Contact link changed during sync")
		if key(doc.carddav_href) != path:
			return 0
		if not doc.archived and not doc.exclude_from_address_book:
			if managed:
				policy.missing(account, doc)
				return 0
			frappe.db.set_value("Contact", doc.name, {"archived": 1, "carddav_etag": None})
			mark_synced(doc.name)
			return 1
	if review and review.reason in ("Possible duplicate", "Inactive contact"):
		current = frappe.get_doc(policy.REVIEW, review.name, for_update=True)
		if current.status == "Pending" and key(current.resource) == path:
			frappe.db.set_value(policy.REVIEW, review.name, "status", "Withdrawn")
	return 0
