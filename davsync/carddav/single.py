"""Operator-only preview and approval for one existing, reviewed CardDAV link."""

import json

import frappe

from davsync.carddav import address_review, policy, push, vcard, write_intent
from davsync.carddav.client import CardDAVError, check_validator


class Stop(CardDAVError):
	"""Only fixed, non-sensitive messages from this command may reach the console."""


def locked_target(account, contact):
	settings = frappe.get_doc(policy.ACCOUNT, account, for_update=True)
	if (
		settings.name != account
		or not settings.enabled
		or settings.push_enabled != 0
		or not settings.frappe_authoritative
		or not settings.address_book_url
	):
		raise Stop("Require an exact enabled, authoritative account with push off and a configured book.")
	doc = frappe.get_doc("Contact", contact, for_update=True)
	if (
		doc.name != contact
		or doc.carddav_account != account
		or not all((doc.carddav_uid, doc.carddav_href, doc.carddav_etag, doc.carddav_raw))
		or doc.archived
		or doc.exclude_from_address_book
		or not push.is_visible(doc, settings.owner_user)
	):
		raise Stop("Require the exact active, visible Contact and its complete existing link.")
	if (
		policy.held(account, contact, linked=False)
		or policy.pending(account, remote_uid=doc.carddav_uid)
		or policy.pending(account, resource=doc.carddav_href)
		or write_intent.pending_update(contact)
	):
		raise Stop("Resolve outstanding reviews or writes first.")
	check_validator(doc.carddav_etag)
	push.verified_card(doc.carddav_raw, doc.carddav_uid)
	push.check_location(account, doc, doc.carddav_href)
	return settings, doc


def expect_street(doc, rows, text, expectation):
	"""Require precisely one street substitution, including unchanged opaque properties."""
	role, before, after = expectation
	props = vcard.parse_props(vcard.unfold(doc.carddav_raw))
	matches = [
		prop
		for prop in props
		if prop.name == "ADR" and address_review.slot(vcard.parse_address(prop, props)["type"]) == role
	]
	if role not in ("home", "work", "other") or len(matches) != 1 or not before or not after:
		raise Stop("Expected one unambiguous street correction.")
	targets = [
		row.name
		for row in rows
		if not row.disabled
		and row.address_type not in ("Billing", "Shipping")
		and address_review.slot(row.carddav_type or push.ADDRESS_LABELS.get(row.address_type)) == role
	]
	if len(targets) != 1:
		raise Stop("Expected one current local address for this role.")
	address_review.check_target(doc, {"decision": address_review.CORRECT, "target": targets[0], "slot": role})
	prop = matches[0]
	parts = vcard.split_unescaped(prop.value, ";")
	if len(parts) < 3 or vcard.unescape(parts[2]) != before or before == after:
		raise Stop("Accepted street does not match the requested correction.")
	parts[2] = vcard.escape(after)
	prop.line = prop.head + ":" + ";".join(parts)
	if not push.same_update("\n".join(p.line for p in props), text):
		raise Stop("Proposal differs from the requested street correction.")


def fingerprint(settings, doc, text, street, davmail):
	# REV changes at render time. Everything else, including the accepted version
	# and destination, must be identical when the operator returns to approve.
	return policy.digest(
		json.dumps(
			[
				frappe.local.site,
				settings.name,
				settings.owner_user,
				settings.server_url,
				settings.address_book_url,
				settings.username,
				settings.davmail_graph,
				davmail,
				doc.name,
				doc.carddav_uid,
				doc.carddav_href,
				doc.carddav_etag,
				policy.digest(doc.carddav_raw),
				push.proposal_hash(text),
				street,
			]
		)
	)


def verify_committed(doc):
	# A new connection must see both acceptance and removal of the durable hold.
	with write_intent.independent_database() as db:
		rows = db.sql(
			"""SELECT carddav_account, carddav_uid, carddav_href, carddav_etag,
			carddav_raw, carddav_synced_at FROM `tabContact` WHERE name=%s""",
			(doc.name,),
			as_dict=True,
		)
		if len(rows) != 1 or any(value != doc.get(key) for key, value in rows[0].items()):
			raise Stop("Committed metadata could not be verified. Inspect read-only. Do not retry.")
	if write_intent.has_unresolved(doc.carddav_account):
		raise Stop("A write is outstanding. Inspect read-only. Do not retry.")


def push_one(account, contact, *, approve=None, street=None):
	"""Never dispatch to a batch, queue, create, delete, unlink or merge operation."""
	if frappe.session.user != "Administrator" or getattr(frappe.local, "request", None) is not None:
		raise Stop("Run from the administrator bench CLI only.")
	if any(not isinstance(key, str) or not key.strip() for key in (account, contact)):
		raise Stop("One account and one Contact document name are required.")
	with write_intent.account_operation(account), push.country_cache():
		settings, doc = locked_target(account, contact)
		# Lock address rows and current links before rendering address-only edits.
		rows = policy.address_versions(contact)
		card = push.card_from_contact(doc)
		push.check_outgoing_addresses(doc, card)
		text = vcard.render(card, doc.carddav_raw)
		if street:
			expect_street(doc, rows, text, street)
		client = push.CardDAVClient(account)
		href, etag, remote = push.read_verified_target(client, account, doc, text)
		if (
			href != doc.carddav_href
			or etag != doc.carddav_etag
			or not push.same_update(doc.carddav_raw, remote.raw)
		):
			raise Stop("Remote link or accepted version changed. Review before proceeding.")
		code = fingerprint(settings, doc, text, street, client.davmail)
		if approve is not None and approve != code:
			raise Stop("Approval does not match this contact, version and proposal.")
		if push.same_update(text, remote.raw):
			return "Unchanged. No write."
		push.check_update_protection(client, href, etag, text, remote)
		if approve is None:
			base, proposal = policy.values(remote), policy.values(vcard.parse(text))
			fields = ", ".join(key for key in base if base[key] != proposal[key]) or "vCard representation"
			return f"Preview only. Changed fields: {fields}. Approval code: {code}"

		# The normal update path persists an intent before its single conditional
		# PUT. Any exception (including a changed location) must escape and roll back.
		push.update_card(client, account, doc, href, text, etag)
		if (
			doc.carddav_href != href
			or doc.carddav_etag == etag
			or not doc.carddav_synced_at
			or (street and not push.same_update(text, doc.carddav_raw))
		):
			raise Stop("Unexpected update metadata. Inspect the outstanding intent. Do not retry.")
	verify_committed(doc)
	return "Updated. Remote read-back and committed metadata verified. No unresolved account writes."


def first_export(account, contact, *, approve=None):
	"""An operator reviews one unlinked card and one destination, never a batch."""
	import uuid

	if frappe.session.user != "Administrator" or getattr(frappe.local, "request", None) is not None:
		raise Stop("Run from the administrator bench CLI only.")
	with write_intent.account_operation(account), push.country_cache():
		settings = frappe.get_doc(policy.ACCOUNT, account, for_update=True)
		doc = frappe.get_doc("Contact", contact, for_update=True)
		if (settings.name != account or doc.name != contact
				or not push.can_push(account) or not push.pull_completed(account)
				or not push.is_visible(doc, settings.owner_user) or doc.archived or doc.exclude_from_address_book
				or any(doc.get(k) for k in push.UNLINK_FIELDS) or doc.carddav_synced_at
				or policy.held(None, contact, linked=False) or write_intent.pending_update(contact)
				or frappe.db.exists(write_intent.DOCTYPE, {"contact_name": contact})):
			raise Stop("Check account, completed pull, visibility, identity, reviews and pending writes.")
		rows = policy.address_versions(contact)
		card = push.card_from_contact(doc)
		push.check_outgoing_addresses(doc, card)
		client = push.CardDAVClient(account)
		listed, _, _, full = client.list_all()
		paths = {path for path, _ in listed}
		cards = client.multiget(sorted(paths)) if paths else []
		if not full or len(cards) != len(listed) or {(h, t) for h, t, _ in cards} != set(listed):
			raise Stop("Incomplete address book. Pull and review before exporting.")
		inventory = {}
		uids = set()
		for path, tag, raw in cards:
			check_validator(tag)
			key = client.member_key(path)
			remote = vcard.plain_card(vcard.parse(raw))
			if not remote.uid or remote.uid in uids or key in inventory:
				raise Stop("Review the existing address book identities first.")
			push.verified_card(raw, remote.uid)
			inventory[key] = (remote.uid, tag, push.proposal_hash(raw))
			uids.add(remote.uid)
			if ((card.given.casefold(), card.family.casefold()) == (remote.given.casefold(), remote.family.casefold())
					or {push.email_key(v) for v, _ in remote.emails} & {push.email_key(v) for v, _ in card.emails}
					or {push.phone_key(v) for v, _ in remote.phones} & {push.phone_key(v) for v, _ in card.phones}):
				raise Stop("Possible duplicate. Review the address book before exporting.")
		# Bind all exported properties (including photo) without generating a new
		# random UID on each preview. Allocate the real UID only after approval.
		card.uid = "PREVIEW"
		code = policy.digest(json.dumps([frappe.local.site, account, settings.modified, settings.owner_user,
			settings.address_book_url, settings.server_url, settings.username, contact, doc.owner, doc.modified,
			rows, policy.values(card), push.proposal_hash(vcard.render(card, "")), inventory], default=str, sort_keys=True))
		if approve is None:
			return f"Preview only. First export of {contact} to {account}. Approval code: {code}"
		if approve != code:
			raise Stop("Review the current Contact and destination again.")
		card.uid = str(uuid.uuid4()).upper()
		href = f"{push.book_path(settings.address_book_url)}{card.uid}.vcf"
		push.create_card(client, account, doc, href, card, vcard.render(card, ""), inventory=inventory)
	verify_committed(doc)
	return "Created. Remote read-back and committed identity verified."
