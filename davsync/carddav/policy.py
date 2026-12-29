"""Opt-in incoming contact policy. Never advance the accepted vCard while review is pending."""

import hashlib
import json
from dataclasses import replace
from email.utils import getaddresses

import frappe
from frappe import _
from frappe.core.doctype.file.utils import get_content_hash
from frappe.utils import cstr, now_datetime

from davsync.carddav import address_usage, vcard
from davsync.carddav.adapter import get_adapter

ACCOUNT = "CardDAV Account"
REVIEW = address_usage.REVIEW
GROUPS = ("emails", "phones", "names", "org", "title", "birthday", "addresses")


def enabled(account):
	return frappe.db.get_value(ACCOUNT, account, "frappe_authoritative") == 1


def pending(account, **filters):
	return frappe.db.exists(REVIEW, dict(account=account, status="Pending", **filters))


def held(account, contact, linked=True):
	scope = {"account": account} if account else {}
	# A candidate must not be independently exported before its identity is settled.
	if frappe.db.exists(REVIEW, dict(**scope, status="Pending", contact_name=contact)):
		return True
	if linked:
		return False
	return any(
		contact in json.loads(data)["candidates"]
		for data in frappe.get_all(
			REVIEW,
			filters=dict(**scope, status="Pending", reason="Possible duplicate"),
			pluck="changes",
		)
	)


def digest(value):
	return hashlib.sha256(value.encode()).hexdigest()


def comparable_addresses(addresses):
	from davsync.carddav import pull

	# Keep unknown values distinct from omissions. Do not mutate the accepted vCard.
	result = []
	for address in addresses:
		# Providers can clear a slot by sending an empty ADR instead of dropping it.
		if not any(cstr(address.get(key)).strip() for key in vcard.ADR_KEYS):
			continue
		raw = cstr(address.get("country")).strip()
		# The Country link alone cannot distinguish an England-to-Wales change.
		result.append({**address, "country": pull.uk_nation(raw) or pull.country_for(raw) or raw})
	return sorted(result, key=vcard.address_key)


def values(card, *, resolve_countries=True):
	addresses = (
		comparable_addresses(card.addresses)
		if resolve_countries
		else sorted(card.addresses, key=vcard.address_key)
	)
	return {
		"names": [card.given, card.family, card.prefix, card.suffix, card.fn],
		"org": card.org,
		"title": card.title,
		"birthday": card.birthday,
		"emails": sorted(card.emails),
		"phones": sorted(card.phones),
		"addresses": addresses,
		"notes": card.note,
		"photo": get_content_hash(card.photo) if card.photo else None,
	}


def local_values(doc, *, resolve_countries=True):
	from davsync.carddav import pull, push

	with push.country_cache():
		local = values(vcard.plain_card(push.card_from_contact(doc)), resolve_countries=resolve_countries)
	local["notes"] = doc.notes or ""
	photo = pull.photo_file(doc)
	local["photo"] = photo.content_hash if photo else doc.image
	return local


def address_versions(name):
	# Lock linked address rows before comparing the proposal and keep locks until commit.
	linked = address_usage.linked_addresses("Contact", name, lock=True)
	if not linked:
		return []
	return frappe.db.get_values(
		"Address",
		filters={"name": ["in", linked]},
		as_dict=True,
		fieldname=[
			"name",
			"modified",
			"disabled",
			"address_type",
			"is_primary_address",
			"is_shipping_address",
			"address_line1",
			"address_line2",
			"city",
			"state",
			"country",
			"pincode",
			"carddav_type",
		],
		order_by="name",
		for_update=True,
	)


def snapshot(doc):
	if not doc:
		return ""
	return digest(
		json.dumps(
			[
				doc.modified,
				doc.address,
				doc.carddav_etag,
				doc.archived,
				doc.exclude_from_address_book,
				doc.user,
				address_versions(doc.name),
				# Keep existing snapshot hashes independent of comparison normalisation.
				local_values(doc, resolve_countries=False),
			],
			sort_keys=True,
			default=str,
		)
	)


def review_details(changes):
	return json.dumps(changes, ensure_ascii=False, indent=2, default=str).replace("<", "\\u003c")


def queue(account, href, uid, reason, changes, doc=None, card=None, etag=None):
	# Account operation lock serialises pulls, pushes and decisions for this address book.
	if doc and reason in ("Conflict", "Update") and (doc.archived or doc.exclude_from_address_book):
		reason = "Inactive contact"
		changes = dict(archived=doc.archived, excluded=doc.exclude_from_address_book, proposed=changes)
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
		changes=review_details(changes),
	)
	if existing and all((row.get(k) or "") == v for k, v in data.items()):
		return
	row.update(data)
	row.save(ignore_permissions=True)


def canonical_email(raw):
	raw = cstr(raw).strip().lower()
	addresses = getaddresses([raw])
	if len(addresses) != 1 or "\n" in raw or "\r" in raw:
		return ""
	return frappe.utils.validate_email_address(raw)


def email_card(card, *, strict=False):
	emails = [(canonical_email(raw), label) for raw, label in card.emails]
	if strict and any(not address for address, _label in emails):
		frappe.throw(_("Use a single valid email address per entry in the address book."))
	return replace(card, emails=emails)


def candidates(account, card, link):
	from davsync.carddav import pull

	owner = frappe.db.get_value(ACCOUNT, account, "owner_user")
	matches = {
		name
		for name in pull.contacts_by_email(email_card(card))
		if pull.is_reachable(frappe.db.get_value("Contact", name, ["owner"], as_dict=True), name, owner)
	}
	matches.update(pull.name_candidates(card, link))
	return sorted(matches)


def user_match(card):
	emails = {email for email, _label in email_card(card).emails if email}
	return bool(emails and frappe.db.exists("User", {"email": ["in", list(emails)]}))


def possible_duplicate(account, href, etag, card, link):
	if frappe.db.exists(REVIEW, dict(account=account, remote_uid=card.uid, status="Ignored")):
		return True
	matches = candidates(account, card, link)
	if (
		not matches
		and all(canonical_email(e) for e, _label in card.emails)
		and not user_match(card)
		and not pending(account, remote_uid=card.uid)
	):
		return False
	queue(
		account,
		href,
		card.uid,
		"Possible duplicate",
		dict(candidates=matches, matches_user=user_match(card), incoming=values(card)),
		card=card,
		etag=etag,
	)
	return True


def active_addresses(name):
	linked = address_usage.linked_addresses("Contact", name)
	return (
		frappe.get_all("Address", filters={"name": ["in", linked], "disabled": 0}, pluck="name")
		if linked
		else []
	)


def select_single(name):
	rows = active_addresses(name)
	if len(rows) == 1 and not frappe.db.get_value("Contact", name, "address"):
		frappe.db.set_value("Contact", name, "address", rows[0], update_modified=False)


def changed_groups(base, remote, local):
	changed = {k for k, v in remote.items() if v != base.get(k)}
	# Two independent edits can already agree. Never add a second copy for that case.
	if local["addresses"] == remote["addresses"]:
		changed.discard("addresses")
	return changed


def incoming(account, name, href, etag, card):
	from davsync.carddav import pull

	doc = frappe.get_doc("Contact", name, for_update=True)
	if doc.carddav_account != account or doc.carddav_uid != card.uid:
		frappe.throw(_("Contact identity changed during sync."))
	# Duplicate UID checks in apply_card have confirmed the old resource is gone.
	# Follow its location immediately, retaining the accepted raw card and ETag.
	if doc.carddav_href != href:
		frappe.db.set_value("Contact", name, "carddav_href", href, update_modified=False)
		doc.carddav_href = href
	base = values(vcard.plain_card(vcard.parse(doc.carddav_raw))) if doc.carddav_raw else {}
	remote = values(card)
	local = local_values(doc)
	changed = changed_groups(base, remote, local)
	conflicts = {k for k in changed if local[k] != base.get(k) and local[k] != remote[k]}
	config = frappe.db.get_value(ACCOUNT, account, ["auto_" + k for k in GROUPS], as_dict=True)
	review = {k for k in changed if not config.get("auto_" + k) or not remote[k]}
	if "emails" in changed:
		emails = [canonical_email(e) for e, _label in card.emails]
		if (
			doc.user
			or user_match(card)
			or not all(emails)
			or len(set(emails)) != len(emails)
			or len(emails) < len(base.get("emails", []))
		):
			review.add("emails")
	if "phones" in changed:
		phones = [pull.normalized_phone(number) for number, _label in card.phones]
		if not all(phones) or len(set(phones)) != len(phones) or len(phones) < len(base.get("phones", [])):
			review.add("phones")
	if "addresses" in changed and (
		doc.address
		or local["addresses"]
		or len(card.addresses) != 1
		or not complete_address(card.addresses[0])
	):
		review.add("addresses")
	if "org" in changed and get_adapter().link_doctype:
		review.add("org")
	if "emails" in changed and any(n != name for n in pull.contacts_by_email(email_card(card))):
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


def apply(doc, card, href, etag, groups, action, review=None, items=None):
	from davsync.carddav import pull, push

	# Only change the groups edited remotely. Preserve unrelated local edits for a later push.
	local = local_values(doc)
	base = values(vcard.plain_card(vcard.parse(doc.carddav_raw))) if doc.carddav_raw else {}
	outgoing = any(local[k] != base.get(k) for k in GROUPS if k not in groups and k != "addresses")
	if "addresses" not in groups:
		outgoing = outgoing or local["addresses"] != comparable_addresses(card.addresses)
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
		pull.set_emails(doc, email_card(card, strict=True).emails, True)
	if "phones" in groups:
		pull.set_phones(doc, card.phones, True)
	if "addresses" in groups:
		if review is not None:
			from davsync.carddav import address_review

			address_review.apply(doc, review, items)
		else:
			# Only the explicit opt-in for a complete first address can reach this path.
			if (
				doc.address
				or active_addresses(doc.name)
				or len(card.addresses) != 1
				or not complete_address(card.addresses[0])
			):
				frappe.throw(_("Review the address changes first."))
			addr = card.addresses[0]
			doc.address = pull.insert_address(
				"Contact",
				doc.name,
				doc.full_name or doc.name,
				pull.address_fields(addr),
				cstr(addr.get("type")),
			).name
	if groups:
		doc.save(ignore_permissions=True)
	if "photo" in groups:
		pull.set_photo(doc, card, True)
	if review is not None and items is not None:
		# Mark history before reading the final set. All writes share the approval transaction.
		review.status = "Resolved"
		review.reviewer = frappe.session.user
		review.decision = review.decision or action
		review.save(ignore_permissions=True)
		outgoing = outgoing or comparable_addresses(push.addresses(doc, card)) != comparable_addresses(
			card.addresses
		)
	outgoing = outgoing or action == "Keep Frappe"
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


def complete_address(addr):
	from davsync.carddav import pull

	fields = pull.address_fields(addr)
	return all(fields.get(key) for key in ("address_line1", "city", "country"))


def missing(account, doc):
	queue(account, doc.carddav_href, doc.carddav_uid, "Remote deletion", {"frappe": local_values(doc)}, doc)


def difference(doc, card):
	base = values(vcard.plain_card(vcard.parse(doc.carddav_raw))) if doc.carddav_raw else {}
	remote = values(vcard.plain_card(card))
	local = local_values(doc)
	return {k: dict(frappe=local[k], incoming=remote[k]) for k in sorted(changed_groups(base, remote, local))}


@frappe.whitelist(methods=["POST"])
def address_options(change: str, revision: str):
	"""Build choices from server records, including reviews saved before per-address decisions."""
	from davsync.carddav import address_review

	frappe.only_for("System Manager")
	row = frappe.get_doc(REVIEW, change)
	row.check_permission("read")
	if row.status != "Pending" or row.reason not in ("Conflict", "Update") or str(row.modified) != revision:
		frappe.throw(_("The review has changed. Reload before deciding."))
	frappe.get_doc(ACCOUNT, row.account).check_permission("write")
	doc = frappe.get_doc("Contact", row.contact_name)
	doc.check_permission("write")
	if doc.carddav_account != row.account or doc.carddav_uid != row.remote_uid:
		frappe.throw(_("The contact link has changed. Run sync again."))
	if row.snapshot != snapshot(doc):
		return {"stale": True}
	proposal = json.loads(row.changes).get("addresses")
	if not proposal:
		frappe.throw(_("There are no address changes to review."))
	return {"items": address_review.plan(doc, proposal["incoming"])}


@frappe.whitelist(methods=["POST"])
def decide(change: str, action: str, revision: str, address_choices: str | None = None):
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
	if write_intent.has_unresolved(account):
		frappe.throw(_("Reconcile the outstanding contact write before deciding this review."))
	client = pull.CardDAVClient(account)
	doc = None
	if row.contact_name:
		doc = frappe.get_doc("Contact", row.contact_name, for_update=True)
		doc.check_permission("write")
		if doc.carddav_account != account or doc.carddav_uid != row.remote_uid:
			frappe.throw(_("The contact link has changed. Run sync again."))
		if (row.reason == "Remote deletion"
				and client.member_key(row.resource) != client.member_key(doc.carddav_href)):
			frappe.throw(_("The contact link has changed. Run sync again."))
		if row.snapshot != snapshot(doc):
			if row.reason == "Remote deletion":
				missing(account, doc)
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
			path = client.member_key(row.resource)
			known, reviews = pull.local_inventory(account, client.member_key, True)
			if (not doc or path not in known or known[path].name != doc.name
					or path not in reviews or reviews[path].name != row.name):
				frappe.throw(_("The contact link has changed. Run sync again."))
			book = push.verified_inventory(client)
			pull.check_identities(((key, entry[3]) for key, entry in book.items()), known, reviews,
				(known.keys() | reviews.keys()) - book.keys())
			if path in book or any(card.uid == row.remote_uid for _, _, _, card in book.values()):
				frappe.throw(_("Cannot confirm deletion. Run sync again."))
			if action == "Archive":
				push.store(doc, dict(archived=1, carddav_etag=None, carddav_synced_at=now_datetime()))
			else:
				push.store(doc, {"exclude_from_address_book": 1, "carddav_etag": None})
		else:
			text, etag = client.read_card(row.resource)
			card = vcard.plain_card(vcard.parse(text))
			card.uid = card.uid or row.resource
			if card.uid != row.remote_uid or etag != row.etag or digest(card.raw) != row.remote_hash:
				frappe.throw(_("Remote contact changed. Run sync again and reload this review."))
			if row.reason == "Inactive contact":
				if action == "Keep inactive":
					status = "Ignored"
				elif action == "Restore and review":
					push.store(doc, dict(archived=0, exclude_from_address_book=0))
					queue(account, row.resource, card.uid, "Update", difference(doc, card), doc, card, etag)
					return "restored"
				else:
					frappe.throw(_("Choose whether to restore this contact first."))
			elif row.reason == "Possible duplicate":
				link = get_adapter().contact_link(card)
				proposal = json.loads(row.changes)
				if candidates(account, card, link) != proposal["candidates"] or user_match(
					card
				) != proposal.get("matches_user", False):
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
				diff = difference(doc, card)
				# Legacy proposals stored raw countries. Recheck their meaning before
				# applying a decision, including moves that are now just an omission.
				proposed = json.loads(row.changes).get("addresses", {}).get("incoming")
				current = diff.get("addresses", {}).get("incoming")
				if (comparable_addresses(proposed) if proposed is not None else None) != current:
					queue(account, row.resource, card.uid, row.reason, diff, doc, card, etag)
					return "refresh"
				groups = set(diff)
				if action == "Keep Frappe":
					groups.clear()
				elif "addresses" in groups:
					from davsync.carddav import address_review

					items = address_review.decisions(doc, current, action, address_choices)
					apply(doc, card, row.resource, etag, groups, action, row, items)
					return status
				elif action != "Accept":
					frappe.throw(_("Invalid change decision."))
				apply(doc, card, row.resource, etag, groups, action)
	frappe.db.set_value(
		REVIEW,
		row.name,
		dict(
			status=status,
			decision=action,
			reviewer=frappe.session.user,
			contact_name=row.contact_name,
		),
	)
	return status
