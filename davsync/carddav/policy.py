"""Opt-in incoming contact policy. Never advance the accepted vCard while review is pending."""

import hashlib
import json

import frappe
from frappe import _
from frappe.utils import cstr, now_datetime

from davsync.carddav import vcard
from davsync.carddav.adapter import get_adapter

ACCOUNT = "CardDAV Account"
REVIEW = "CardDAV Contact Change"
GROUPS = ("emails", "phones", "names", "org", "title", "birthday", "addresses")


def enabled(account):
	return frappe.db.get_value(ACCOUNT, account, "frappe_authoritative") == 1


def pending(account, **filters):
	return frappe.db.exists(REVIEW, dict(account=account, status="Pending", **filters))


def held(account, contact, linked=True):
	# A candidate must not be independently exported before its identity is settled.
	if pending(account, contact_name=contact):
		return True
	if linked:
		return False
	return any(
		contact in json.loads(data)["candidates"]
		for data in frappe.get_all(
			REVIEW,
			filters=dict(account=account, status="Pending", reason="Possible duplicate"),
			pluck="changes",
		)
	)


def digest(value):
	return hashlib.sha256(value.encode()).hexdigest()


def values(card):
	return {
		"names": [card.given, card.family, card.prefix, card.suffix, card.fn],
		"org": card.org,
		"title": card.title,
		"birthday": card.birthday,
		"emails": sorted(card.emails),
		"phones": sorted(card.phones),
		"addresses": sorted(card.addresses, key=vcard.address_key),
		"notes": card.note,
		"photo": hashlib.sha256(card.photo).hexdigest() if card.photo else None,
	}


def local_values(doc):
	from davsync.carddav import pull, push

	with push.country_cache():
		local = values(push.card_from_contact(doc))
	local["notes"] = doc.notes or ""
	photo = pull.photo_file(doc)
	local["photo"] = photo.content_hash if photo else doc.image
	return local


def snapshot(doc):
	if not doc:
		return ""
	return digest(
		json.dumps(
			[doc.modified, doc.address, doc.carddav_etag, local_values(doc)], sort_keys=True, default=str
		)
	)


def queue(account, href, uid, reason, changes, doc=None, card=None, etag=None):
	# Account operation lock serialises pulls, pushes and decisions for this address book.
	key = dict(account=account, remote_uid=uid)
	existing = pending(**key)
	row = frappe.get_doc(REVIEW, existing) if existing else frappe.new_doc(REVIEW)
	data = dict(
		**key,
		status="Pending",
		reason=reason,
		resource=href,
		etag=etag or "",
		contact_name=doc.name if doc else "",
		snapshot=snapshot(doc),
		remote_hash=digest(card.raw) if card else "",
		changes=json.dumps(changes, ensure_ascii=False, indent=2, default=str).replace("<", "\\u003c"),
	)
	if existing and all((row.get(k) or "") == v for k, v in data.items()):
		return
	row.update(data)
	row.save(ignore_permissions=True)


def candidates(account, card, link):
	from davsync.carddav import pull

	owner = frappe.db.get_value(ACCOUNT, account, "owner_user")
	matches = {
		name
		for name in pull.contacts_by_email(card)
		if pull.is_reachable(frappe.db.get_value("Contact", name, ["owner"], as_dict=True), name, owner)
	}
	matches.update(pull.name_candidates(card, link))
	return sorted(matches)


def possible_duplicate(account, href, etag, card, link):
	if frappe.db.exists(REVIEW, dict(account=account, remote_uid=card.uid, status="Ignored")):
		return True
	matches = candidates(account, card, link)
	if not matches and not pending(account, remote_uid=card.uid):
		return False
	queue(
		account,
		href,
		card.uid,
		"Possible duplicate",
		dict(candidates=matches, incoming=values(card)),
		card=card,
		etag=etag,
	)
	return True


def active_addresses(name):
	linked = frappe.get_all(
		"Dynamic Link",
		filters=dict(parenttype="Address", link_doctype="Contact", link_name=name),
		pluck="parent",
	)
	return (
		frappe.get_all("Address", filters={"name": ["in", linked], "disabled": 0}, pluck="name")
		if linked
		else []
	)


def select_single(name):
	rows = active_addresses(name)
	if len(rows) == 1 and not frappe.db.get_value("Contact", name, "address"):
		frappe.db.set_value("Contact", name, "address", rows[0], update_modified=False)


def incoming(account, name, href, etag, card):
	from davsync.carddav import pull

	doc = frappe.get_doc("Contact", name, for_update=True)
	if doc.carddav_account != account or doc.carddav_uid != card.uid:
		frappe.throw(_("Contact identity changed during sync."))
	base = values(vcard.plain_card(vcard.parse(doc.carddav_raw))) if doc.carddav_raw else {}
	remote = values(card)
	local = local_values(doc)
	changed = {k for k, v in remote.items() if v != base.get(k)}
	conflicts = {k for k in changed if local[k] != base.get(k) and local[k] != remote[k]}
	config = frappe.db.get_value(ACCOUNT, account, ["auto_" + k for k in GROUPS], as_dict=True)
	review = {k for k in changed if not config.get("auto_" + k) or not remote[k]}
	for group in ("emails", "phones"):
		if group in changed and len(remote[group]) < len(base.get(group, [])):
			review.add(group)
	if "emails" in changed and any(
		not frappe.utils.validate_email_address(email) for email, _label in card.emails
	):
		review.add("emails")
	if "phones" in changed and any(not pull.normalized_phone(number) for number, _label in card.phones):
		review.add("phones")
	if "addresses" in changed and (doc.address or local["addresses"] or len(card.addresses) != 1):
		review.add("addresses")
	if "org" in changed and get_adapter().link_doctype:
		review.add("org")
	if "emails" in changed and any(n != name for n in pull.contacts_by_email(card)):
		review.add("emails")
	if "names" in changed and (
		not (card.given or card.family)
		or any(
			before and not after
			for before, after in zip(base.get("names", []), remote["names"], strict=False)
		)
	):
		review.add("names")
	if (
		review
		or conflicts
		or not base
		or doc.archived
		or doc.exclude_from_address_book
		or pending(account, remote_uid=card.uid)
	):
		diff = {k: dict(frappe=local[k], incoming=remote[k]) for k in sorted(changed)}
		queue(account, href, card.uid, "Conflict" if conflicts else "Update", diff, doc, card, etag)
		return name, "skipped"
	apply(doc, card, href, etag, changed, "Accept")
	return name, "updated"


def apply(doc, card, href, etag, groups, action):
	from davsync.carddav import pull, push

	# Only change the groups edited remotely. Preserve unrelated local edits for a later push.
	local = local_values(doc)
	base = values(vcard.plain_card(vcard.parse(doc.carddav_raw))) if doc.carddav_raw else {}
	outgoing = any(local[k] != base.get(k) for k in GROUPS if k not in groups)
	if "names" in groups:
		doc.first_name = card.given or ("" if card.family else pull.fallback_name(card))
		doc.last_name = card.family
		doc.salutation = pull.salutation(card.prefix)
		doc.name_suffix = card.suffix or None
	if "org" in groups:
		link_type = get_adapter().link_doctype
		if link_type and any(link.link_doctype == link_type for link in doc.links):
			frappe.throw(_("Manage the linked organisation in Frappe first."))
		doc.company_name = card.org or None
	if "title" in groups:
		doc.designation = card.title or None
	if "birthday" in groups:
		doc.birthday = card.birthday or None
	if "notes" in groups:
		doc.notes = card.note or None
	if "emails" in groups:
		pull.set_emails(doc, card.emails, True)
	if "phones" in groups:
		pull.set_phones(doc, card.phones, True)
	if "addresses" in groups:
		change_address(doc, card, action)
	if groups:
		doc.save(ignore_permissions=True)
	if "photo" in groups:
		pull.set_photo(doc, card, True)
	outgoing = outgoing or action in ("Keep Frappe", "Add address")
	push.store(
		doc,
		dict(
			carddav_href=href,
			carddav_etag=etag,
			carddav_raw=card.raw,
			carddav_synced_at=None if outgoing else now_datetime(),
		),
	)
	if outgoing and push.can_push(doc.carddav_account):
		push.enqueue_push(doc.name)


def change_address(doc, card, action):
	from davsync.carddav import pull

	rows = active_addresses(doc.name)
	if len(card.addresses) != 1 or len(rows) > 1 or (doc.address and doc.address not in rows):
		frappe.throw(_("Reconcile these addresses manually in Frappe, then choose Keep Frappe."))
	addr = card.addresses[0]
	fields = pull.address_fields(addr)
	if not pull.has_content(fields):
		frappe.throw(_("This address has no usable details."))
	label = cstr(addr.get("type"))
	if rows and action != "Add address":
		old = frappe.get_doc("Address", rows[0], for_update=True)
		old.check_permission("write")
		if old.address_type not in ("Personal", "Other") or old.is_primary_address or old.is_shipping_address:
			frappe.throw(_("Manage billing, shipping and business addresses directly in Frappe."))
		if not pull.only_linked_to(old.name, "Contact", doc.name) or frappe.db.exists(
			"Contact", {"address": old.name, "name": ["!=", doc.name]}
		):
			frappe.throw(_("This address is shared. Resolve the links in Frappe first."))
		if action == "Correct address":
			old.update(fields)
			old.carddav_type = label
			old.save(ignore_permissions=True)
			doc.address = old.name
			return
		if action != "Record move":
			frappe.throw(_("Choose correction, move or additional address."))
		old.disabled = 1
		old.save(ignore_permissions=True)
	elif action in ("Correct address", "Record move"):
		frappe.throw(_("No active address to replace."))
	pull.sync_addresses("Contact", doc.name, doc.full_name or doc.name, [addr], False)
	added = set(active_addresses(doc.name)) - set(rows)
	if len(added) != 1:
		frappe.throw(_("Could not identify one new address."))
	if not rows or action == "Record move":
		doc.address = added.pop()


def missing(account, href, names):
	for name in names:
		doc = frappe.get_doc("Contact", name)
		queue(account, href, doc.carddav_uid, "Remote deletion", {"frappe": local_values(doc)}, doc)
	if not names:
		key = pending(account, resource=href, reason="Possible duplicate")
		if key:
			frappe.db.set_value(REVIEW, key, "status", "Withdrawn")
	return 0


def difference(doc, card):
	base = values(vcard.plain_card(vcard.parse(doc.carddav_raw))) if doc.carddav_raw else {}
	remote = values(vcard.plain_card(card))
	local = local_values(doc)
	return {k: dict(frappe=local[k], incoming=v) for k, v in remote.items() if v != base.get(k)}


@frappe.whitelist(methods=["POST"])
def decide(change: str, action: str, revision: str):
	"""Resolve one reviewed version, with no network writes inside the approval transaction."""
	from davsync.carddav import pull, push, write_intent

	frappe.only_for("System Manager")
	account = frappe.db.get_value(REVIEW, change, "account")
	if not account:
		frappe.throw(_("Unknown review."))
	write_intent.acquire_account_lock_for_transaction(account)
	account_doc = frappe.get_doc(ACCOUNT, account, for_update=True)
	account_doc.check_permission("write")
	row = frappe.get_doc(REVIEW, change, for_update=True)
	row.check_permission("read")
	if row.account != account or not account_doc.enabled or not account_doc.frappe_authoritative:
		frappe.throw(_("Check the account and its sync policy."))
	if row.status != "Pending" or str(row.modified) != revision:
		frappe.throw(_("The review has changed. Reload before deciding."))
	client = pull.CardDAVClient(account)
	doc = None
	if row.contact_name:
		doc = frappe.get_doc("Contact", row.contact_name, for_update=True)
		doc.check_permission("write")
		if doc.carddav_account != account or doc.carddav_uid != row.remote_uid:
			frappe.throw(_("The contact link has changed. Run sync again."))
		if row.snapshot != snapshot(doc):
			if row.reason == "Remote deletion":
				missing(account, row.resource, [doc.name])
			else:
				text, etag = client.read_card(row.resource)
				card = vcard.parse(text)
				if (card.uid or row.resource) != row.remote_uid:
					frappe.throw(_("Remote contact identity changed."))
				queue(
					account, row.resource, row.remote_uid, "Conflict", difference(doc, card), doc, card, etag
				)
			return "refresh"
	status = "Resolved"
	with pull.pull_flags(False):
		if row.reason == "Remote deletion":
			if action not in ("Keep locally", "Archive"):
				frappe.throw(_("Invalid deletion decision."))
			listed, _deleted, _token, full = client.list_all()
			if not full or any(href == row.resource for href, _etag in listed):
				frappe.throw(_("Cannot confirm deletion. Run sync again."))
			# A move to a different resource is not a deletion.
			cards = client.multiget([href for href, _tag in listed])
			if {h for h, _, _raw in cards} != {h for h, _tag in listed}:
				frappe.throw(_("Incomplete address book. Retry after sync."))
			for _href, _etag, raw in cards:
				if vcard.parse(raw).uid == row.remote_uid:
					frappe.throw(_("This contact moved remotely. Run sync again."))
			if action == "Archive":
				push.store(doc, dict(archived=1, carddav_etag=None, carddav_synced_at=now_datetime()))
			else:
				push.store(doc, {**dict.fromkeys(push.UNLINK_FIELDS), "exclude_from_address_book": 1})
		else:
			text, etag = client.read_card(row.resource)
			card = vcard.plain_card(vcard.parse(text))
			card.uid = card.uid or row.resource
			if card.uid != row.remote_uid or etag != row.etag or digest(card.raw) != row.remote_hash:
				frappe.throw(_("Remote contact changed. Run sync again and reload this review."))
			if row.reason == "Possible duplicate":
				link = get_adapter().contact_link(card)
				if candidates(account, card, link) != json.loads(row.changes)["candidates"]:
					possible_duplicate(account, row.resource, etag, card, link)
					return "refresh"
				if action == "Ignore":
					status = "Ignored"
				elif action == "Create separately":
					if frappe.db.exists("Contact", dict(carddav_account=account, carddav_uid=card.uid)):
						frappe.throw(_("This card has already been linked."))
					created, outcome = pull.apply_card(
						account, row.resource, etag, card, False, separate=True
					)
					if outcome != "created":
						frappe.throw(_("Could not import a separate contact."))
					row.contact_name = created
				else:
					frappe.throw(_("Invalid duplicate decision."))
			else:
				groups = set(difference(doc, card))
				options = {"Keep Frappe", "Accept"}
				if "addresses" in groups:
					options.update(("Correct address", "Record move", "Add address"))
				if action not in options:
					frappe.throw(_("Invalid change decision."))
				if action == "Keep Frappe":
					groups.clear()
				apply(doc, card, row.resource, etag, groups, action)
	frappe.db.set_value(
		REVIEW,
		row.name,
		dict(status=status, decision=action, reviewer=frappe.session.user, contact_name=row.contact_name),
	)
	return status
