import hashlib
import json
import re
from collections import Counter, defaultdict
from contextlib import contextmanager
from itertools import islice
from urllib.parse import urlparse

import frappe
from frappe.utils import cstr, now_datetime, validate_email_address
from frappe.utils.background_jobs import is_job_enqueued

from davsync.carddav import address_usage, policy, pull, vcard, write_intent
from davsync.carddav.adapter import get_adapter
from davsync.carddav.client import (
	CardDAVClient,
	CardDAVError,
	ResourceNotFound,
	TransportError,
	check_validator,
	checked_downloads,
	index_listing,
)

MAX_PUSH_PASSES = 3
MAX_PENDING_PUSHES = 100
ADDRESS_LABELS = {"Personal": "home", "Office": "work"}
BIRTHDAY = re.compile(r"\d{4}-\d{2}-\d{2}|--\d{2}-\d{2}")
JOB = "davsync.carddav.push"
FAILED_BACKOFF_SECONDS = 3600
MASS_DELETE_COUNT = 20
MASS_DELETE_WINDOW_SECONDS = 3600
UNLINK_FIELDS = ("carddav_account", "carddav_href", "carddav_etag", "carddav_raw", "carddav_uid")


def dirty_key(contact):
	return f"carddav-push-dirty-{contact}"


def failed_key(contact):
	return f"carddav-push-failed:{contact}"


def push_job(contact):
	return f"carddav-push-{contact}"


def push_accounts():
	return frappe.get_all(
		"CardDAV Account",
		filters={"enabled": 1, "push_enabled": 1},
		fields=["name", "owner_user", "address_book_url"],
		order_by="creation asc",
	)


LOCAL_LIFECYCLE = True
POSTAL_FIELDS = ("address_line1", "address_line2", "city", "state", "pincode", "country",
	"address_type", "carddav_type", "disabled")


def enqueue_contact_push(doc, method=None) -> None:
	if method == "on_trash":
		if (any(doc.get(k) for k in UNLINK_FIELDS)
				or frappe.db.exists(write_intent.DOCTYPE, {"contact_name": doc.name})
				or write_intent.pending_update(doc.name)
				or policy.held(None, doc.name, linked=False)):
			frappe.throw(frappe._("Retain this Contact and its sync history. Archive it locally instead."))
		return
	if frappe.flags.in_carddav_pull or not doc.carddav_account or not doc.carddav_href:
		return
	if not (doc.archived or doc.exclude_from_address_book):
		enqueue_push(doc.name)


def enqueue_push(contact):
	"""Collect once per transaction. Verify the saved version even after savepoint rollback."""
	defer(contact, "Contact", contact, frappe.db.get_value("Contact", contact, "modified"))


def defer(contact, doctype, name, version):
	db = frappe.db
	if not hasattr(db, "_davsync_changes"):
		db._davsync_changes = defaultdict(dict)
		db.after_rollback.add(lambda: db.__dict__.pop("_davsync_changes", None))
		db.after_commit.add(flush_changes)
	# Keep the first pre-edit state across multiple saves of the same Address.
	if doctype == "Contact":
		db._davsync_changes[contact].setdefault((doctype, name), set()).add(version)
	else:
		db._davsync_changes[contact].setdefault((doctype, name), version)


def postal_state(doc, contact):
	if doc and contact in owners(doc):
		return tuple(doc.get(k) for k in POSTAL_FIELDS)


def committed_change(doctype, name, before, contact):
	if doctype == "Contact":
		return frappe.db.get_value(doctype, name, "modified") in before
	doc = frappe.get_doc(doctype, name) if frappe.db.exists(doctype, name) else None
	return postal_state(doc, contact) != before


def flush_changes():
	changes = frappe.db.__dict__.pop("_davsync_changes", {})
	for contact, versions in changes.items():
		if not any(committed_change(dt, name, state, contact)
				for (dt, name), state in versions.items()):
			continue
		account = account_for(contact)
		settings = can_push(account) if account else None
		if not settings or not is_visible(frappe.get_doc("Contact", contact), settings.owner_user):
			continue
		frappe.cache.set_value(dirty_key(contact), 1, expires_in_sec=3600)
		frappe.enqueue(f"{JOB}.run_push", queue="short", job_id=push_job(contact),
			deduplicate=True, contact=contact)


def owners(doc):
	if not doc:
		return set()
	links = doc.get("links") or []
	history = address_usage.former_links(links)
	return {link.link_name for link in links
		if link.link_doctype == "Contact" and link.link_name and link.name not in history}


def on_address_update(doc, method=None) -> None:
	if frappe.flags.in_carddav_pull or not push_accounts():
		return
	trash = method == "on_trash"
	old = doc if trash else doc.get_doc_before_save()
	before, after = owners(old), set() if trash else owners(doc)
	# A link-only move does not edit the card of a remaining resident.
	changed = old and any(old.get(k) != doc.get(k) for k in POSTAL_FIELDS)
	for name in sorted(before | after if changed else before ^ after):
		defer(name, "Address", doc.name, postal_state(old, name))
		# Commit the normal pending signal with the Address. A lost Redis job or
		# a pre-write failure must not hide an edit from the scheduled scan.
		# Lock the Contact so a concurrent worker cannot acknowledge an older
		# version after this transaction. Savepoint rollback restores the signal.
		if not frappe.db.exists("Contact", name):
			continue
		person = frappe.get_doc("Contact", name, for_update=True)
		if (not person.carddav_account or not person.carddav_href or person.archived
				or person.exclude_from_address_book or not person.carddav_synced_at):
			continue
		settings = can_push(person.carddav_account)
		if settings and is_visible(person, settings.owner_user):
			store(person, {"carddav_synced_at": None})


def log_failure(contact, exc):
	frappe.cache.set_value(failed_key(contact), 1, expires_in_sec=FAILED_BACKOFF_SECONDS)
	frappe.log_error(
		title=f"CardDAV push failed: {contact}",
		message=pull.failure_trace(exc),
		reference_doctype="Contact",
		reference_name=contact,
	)


def stop_batch_if_unresolved(account, exc):
	if write_intent.has_unresolved(account):
		frappe.db.commit()
		raise CardDAVError(
			"CardDAV batch stopped because a contact write "
			"is unresolved. Reconcile it before continuing."
		) from exc


def run_push(contact) -> None:
        frappe.set_user("Administrator")
        for _attempt in range(MAX_PUSH_PASSES):
                frappe.cache.delete_value(dirty_key(contact))
                try:
                        account = account_for(contact)
                        if account:
                                with write_intent.account_operation(account):
                                        if account_for(contact) != account:
                                                raise CardDAVError(
                                                        "Contact account changed during push"
                                                )
                                        push_contact(account, contact)
                        else:
                                frappe.db.commit()
                except Exception as exc:
                        frappe.db.rollback()
                        log_failure(contact, exc)
                        return

                if not frappe.cache.get_value(dirty_key(contact)):
                        return



def run_delete(contact, account, href, etag):
	"""Tombstone for old RQ jobs. An old payload cannot authorise remote deletion."""
	return "blocked"


_run_delete = run_delete


class MassDeleteBlocked(Exception):
	pass


def delete_card(client, account, href, etag):
	raise CardDAVError("Remote contact deletion is unavailable.")


def allow_delete(account):
	"""Reserve an attempt before transport. The stop must outlive the worker."""
	key = frappe.cache.make_key(f"carddav-deletes:{account}")
	message = frappe._("Deletion limit reached. Review the account before switching push on again.")
	with write_intent.independent_database() as db:
		# Query Builder methods can bind to the request connection.
		rows = db.sql("SELECT push_enabled FROM `tabCardDAV Account` WHERE name=%s FOR UPDATE", (account,))
		if not rows or not rows[0][0]:
			raise MassDeleteBlocked(message)
		count = frappe.cache.incrby(key, 1)
		if count == 1:
			frappe.cache.expire(key, MASS_DELETE_WINDOW_SECONDS)
		if count <= MASS_DELETE_COUNT:
			return
		db.sql("""UPDATE `tabCardDAV Account` SET push_enabled=0, last_error=%s,
			modified=NOW(6) WHERE name=%s""", (message, account))
	raise MassDeleteBlocked(message)


def account_for(contact):
	if not frappe.db.exists("Contact", contact):
		return None
	doc = frappe.get_doc("Contact", contact)
	if doc.carddav_account and doc.carddav_href and not (doc.archived or doc.exclude_from_address_book):
		return doc.carddav_account


def is_visible(doc, user):
	return doc.owner == user or get_adapter().is_shared(doc.name)


def can_push(account):
	settings = frappe.db.get_value(
		"CardDAV Account",
		account,
		["enabled", "push_enabled", "owner_user", "address_book_url"],
		as_dict=True,
	)
	if settings and settings.enabled and settings.push_enabled and settings.address_book_url:
		return settings
	return None


def push_contact(account: str, contact: str, settings=None, client=None) -> str:
	settings = can_push(account)
	if not settings:
		return "skipped"
	doc = frappe.get_doc("Contact", contact, for_update=True)
	if doc.carddav_account == account and not doc.carddav_href:
		raise CardDAVError("Incomplete contact link. Reconcile before writing.")
	if doc.carddav_account != account or not doc.carddav_href:
		return "skipped"
	if policy.held(account, contact):
		return "review"
	status = sync_card(doc, account, settings, client)
	frappe.cache.delete_value(failed_key(contact))
	return status


def sync_card(doc, account, settings, client):
	if doc.archived or doc.exclude_from_address_book or not is_visible(doc, settings.owner_user):
		if write_intent.pending_update(doc.name):
			raise CardDAVError("Reconcile the outstanding update before resuming sync.")
		return "skipped"
	if doc.carddav_account != account or not doc.carddav_href:
		return "skipped"
	with country_cache():
		return write_card(client or CardDAVClient(account), account, doc, settings.address_book_url)


def push_pending(account: str) -> None:
	with write_intent.account_operation(account):
		return _push_pending(account)


def _push_pending(account: str) -> None:
	settings = can_push(account)
	if not settings:
		return
	client = CardDAVClient(account)
	for contact in pending_contacts(account, settings.owner_user):
		try:
			if not can_push(account):
				return
			push_contact(account, contact, settings, client)
		except MassDeleteBlocked:
			raise
		except Exception as exc:
			frappe.db.rollback()
			log_failure(contact, exc)
			stop_batch_if_unresolved(account, exc)
		frappe.db.commit()


def pending_contacts(account, owner):
	rows = frappe.db.sql(
		f"""select name from `tabContact`
		where (carddav_synced_at is null
			or modified > carddav_synced_at + interval {pull.PENDING_SLACK_SECONDS} second)
		and carddav_account = %s and ifnull(carddav_href, '') != ''
		and archived = 0 and exclude_from_address_book = 0
		and ({get_adapter().visible_condition(owner)})
		order by modified asc, name asc""", (account,), pluck=True,
	)
	due = (name for name in rows if not policy.held(account, name)
		and not frappe.cache.get_value(failed_key(name)) and not is_job_enqueued(push_job(name)))
	return list(islice(due, MAX_PENDING_PUSHES))


def pull_completed(account):
	row = frappe.db.get_value(
		"CardDAV Account", account, ["sync_token", "last_sync", "last_error"], as_dict=True
	)
	return bool(row and (row.sync_token or row.last_sync) and not row.last_error)


def run_push_all(account: str) -> None:
	with write_intent.account_operation(account):
		return _run_push_all(account)


def _run_push_all(account: str) -> None:
	settings = can_push(account)
	if not settings:
		frappe.db.set_value(
			"CardDAV Account",
			account,
			"last_error",
			frappe._("Push is not possible: enable the account and push, and set the address book URL."),
		)
		return
	client = CardDAVClient(account)
	counts = dict.fromkeys(("created", "updated", "unchanged", "failed"), 0)
	contacts = frappe.get_all(
		"Contact",
		filters={"archived": 0, "exclude_from_address_book": 0, "carddav_account": account},
		fields=["name", "exclude_from_address_book", "carddav_href"],
		order_by="creation asc",
	)
	for row in contacts:
		if not row.carddav_href:
			continue
		contact = row.name
		try:
			if not can_push(account):
				return
			status = push_contact(account, contact, settings, client)
		except MassDeleteBlocked:
			raise
		except Exception as exc:
			frappe.db.rollback()
			log_failure(contact, exc)
			stop_batch_if_unresolved(account, exc)
			status = "failed"
		if status in counts:
			counts[status] += 1
		frappe.db.commit()
	frappe.db.set_value(
		"CardDAV Account",
		account,
		"last_result",
		frappe._("Created {0}, updated {1}, unchanged {2}, failed {3} contacts on the server.").format(
			*counts.values()
		),
	)



def creation_values(text):
	"""Compare exported fields independently of UID, folding, order and provider revision."""
	card = vcard.parse(text)
	props = vcard.parse_props(card.raw)
	counts = Counter(prop.name for prop in props)
	if any(counts[k] > 1 for k in ("FN", "N", "ORG", "TITLE", "BDAY", "NOTE", "PHOTO")):
		raise CardDAVError("Ambiguous fields on the created card. Reconcile before retrying.")
	values = policy.values(card)
	# The CRM projection omits additional names, divisions, PO boxes and units.
	# A provider may omit empty components but must not supply a different identity.
	mapped = {"N": (0, 1, 3, 4), "ORG": (0,), "ADR": (2, 3, 4, 5, 6)}
	values["extra_components"] = sorted(
		(prop.name, index, vcard.unescape(part).strip())
		for prop in props if prop.name in mapped
		for index, part in enumerate(vcard.split_unescaped(prop.value, ";"))
		if index not in mapped[prop.name] and part.strip()
	)
	values["kind"] = card.kind
	values["emails"] = sorted((value.strip().casefold(), label.casefold()) for value, label in card.emails)
	values["phones"] = sorted((phone_key(value), label.casefold()) for value, label in card.phones)
	values["names"] = [" ".join(value.split()) for value in values["names"]]
	return values


def verified_inventory(client, *, account=None):
	"""Complete evidence for a deletion decision or a first export."""
	changed, deleted, _token, full = client.list_all()
	if not full or deleted:
		raise CardDAVError("Expected a complete address book listing")
	listed, _ = index_listing(client.member_key, changed)
	paths = [href for href, _tag in changed]
	cards = checked_downloads(client.member_key, listed, client.multiget(paths) if paths else [])
	result, uids = {}, set()
	for href, etag, text in cards:
		card = verified_card(text, allow_group=True)
		if card.uid in uids:
			raise CardDAVError("Duplicate UID in address book")
		result[client.member_key(href)] = (href, etag, text, card)
		uids.add(card.uid)
	if account and any(item.kind == "group" for _, _, _, item in result.values()):
		known, reviews = pull.local_inventory(account, client.member_key, True)
		groups = ((path, item) for path, (_, _, _, item) in result.items() if item.kind == "group")
		pull.check_identities(groups, known, reviews, set())
	return result


def create_card(client, account, doc, href, card, text, *, inventory):
	"""Create once, then reconcile a new provider identity against the approved book."""
	uids = {uid for uid, _, _ in inventory.values()}
	requested = client.member_key(href)
	if requested in inventory or card.uid in uids:
		raise CardDAVError("Proposed identity already exists. Review before exporting.")
	verified_card(text, card.uid)
	approved = creation_values(text)
	intent = write_intent.reserve(
		account, doc.name, card.uid, href
	)

	try:
		location, put_etag = client.put_card(href, text, None)
		write_intent.record_location(intent, location)
		if client.member_key(location) in inventory:
			raise CardDAVError("Returned location already existed. Reconcile before retrying.")

		# A Location can be a readable alias. Neither its validator nor its UID
		# proves that the GET and the canonical listing describe the same person.
		body, version = client.read_card(location)
		check_validator(version)
		alias = verified_card(body)
		if put_etag:
			check_validator(put_etag)
		if (alias.uid in uids or (put_etag and put_etag != version)
				or creation_values(body) != approved):
			raise CardDAVError("Created card differs from the approved export. Reconcile before retrying.")
		book = verified_inventory(client, account=account)
		matches = [key for key, (_, _, _, item) in book.items() if item.uid == alias.uid]
		location_key = client.member_key(location)
		if (len(matches) != 1 or matches[0] in inventory
				or (location_key in book and matches[0] != location_key)):
			raise CardDAVError("Cannot uniquely locate the created contact. Reconcile before retrying.")
		remote_href, remote_etag, remote_text, remote = book[matches[0]]
		if remote.kind == "group" or remote_etag != version or creation_values(remote_text) != approved:
			raise CardDAVError("Listed card differs from the approved export. Reconcile before retrying.")
		# A server may rename both identifiers. Neither original identifier
		# can then belong to another member, even one with unrelated content.
		for key, (_, _, raw, item) in book.items():
			if key == matches[0]:
				continue
			if key == requested or item.uid == card.uid:
				raise CardDAVError("Another resource claims the requested identity. Reconcile before retrying.")
			if key not in inventory and item.kind != "group" and creation_values(raw) == approved:
				raise CardDAVError("Multiple new contacts match the approved export. Reconcile before retrying.")
		# The stored spelling may be absolute, relative or percent encoded.
		locations = {client.member_key(h) for h in (location, remote_href)}
		linked = frappe.db.get_values("Contact", {"carddav_account": account, "name": ["!=", doc.name],
			"carddav_href": ["is", "set"]}, "carddav_href", pluck=True, for_update=True)
		if any(client.member_key(path) in locations for path in linked):
			raise CardDAVError("Returned location is already linked. Reconcile before retrying.")
		if frappe.db.exists("Contact", {"carddav_account": account, "carddav_uid": remote.uid,
				"name": ["!=", doc.name]}):
			raise CardDAVError("Returned identity is already linked. Reconcile before retrying.")

	except Exception as exc:
		write_intent.mark_uncertain(intent, exc)
		raise

	store(
		doc,
		{
			"carddav_account": account,
			"carddav_uid": remote.uid,
			"carddav_href": remote_href,
			"carddav_etag": remote_etag,
			"carddav_raw": remote.raw,
			"carddav_synced_at": now_datetime(),
		},
	)
	write_intent.complete(intent)
	return "created"


def write_card(client, account, doc, book_url):
	pending = write_intent.pending_update(doc.name)
	if pending:
		return recover_update(client, account, doc, pending)
	card = card_from_contact(doc)
	href = doc.carddav_href
	if not href:
		raise CardDAVError("First export requires explicit approval.")

	text = vcard.render(card, doc.carddav_raw or "")
	if doc.carddav_href and doc.carddav_etag and same_card(text, doc.carddav_raw):
		store(doc, {"carddav_synced_at": now_datetime()})
		return "unchanged"
	managed = policy.enabled(account)
	check_outgoing_addresses(doc, card)

	if not doc.carddav_etag:
		raise CardDAVError(
			"Existing contact requires reconciliation before writing"
		)

	# Verify identity and version before modifying the server.
	if not doc.carddav_uid:
		raise CardDAVError("Existing contact has no verified UID")

	href, current_etag, current = read_verified_target(client, account, doc, text)

	if current_etag == doc.carddav_etag:
		if not same_update(doc.carddav_raw, current.raw):
			raise CardDAVError("Contact changed without a new ETag. Pull before retrying.")
	elif same_update(text, current.raw):
		# The provider may have committed a previous request before a timeout,
		# process exit or rollback. The listed GET already proves convergence.
		return accept_update(account, doc, href, current_etag, current)
	else:
		if managed:
			# A push can beat the scheduled pull. Never merge an unseen remote revision.
			if country_omission_only(doc.carddav_raw, current.raw):
				# Let pull accept the new ETag before retrying the local edit.
				store(doc, {"carddav_synced_at": None})
				return "deferred"
			policy.queue(
				account,
				href,
				current.uid,
				"Conflict",
				policy.difference(doc, current),
				doc,
				current,
				current_etag,
			)
			return "review"
		if client.davmail is True:
			raise CardDAVError("DavMail contact changed. Review the new revision before updating.")
		# Merge remote-only properties using the verified resource.
		take_remote_only(doc, current)
		doc.carddav_raw = current.raw
		card = card_from_contact(doc)
		card.uid = current.uid
		text = vcard.render(card, current.raw)
		verified_card(text, doc.carddav_uid)

	check_update_protection(client, href, current_etag, text, current)
	return update_card(client, account, doc, href, text, current_etag)


def read_verified_target(client, account, doc, text):
	verified_card(text, doc.carddav_uid)
	href, etag, raw = client.read_update_target(doc.carddav_href, doc.carddav_uid, doc.carddav_etag)
	current = verified_card(raw, doc.carddav_uid)
	check_location(account, doc, href)
	return href, etag, current


def check_update_protection(client, href, current_etag, text, current):
	client.check_update_guard(href, current_etag)
	proposal = vcard.parse(text)
	if country_holds(current.addresses, proposal.addresses):
		raise CardDAVError("Review the postal country in the address book before updating this contact.")
	check_collapsed_entries(current.phones, proposal.phones, phone_key, "telephone")
	check_collapsed_entries(current.emails, proposal.emails, email_key, "email")
	if client.davmail is True and photo_lines(text) != photo_lines(current.raw):
		raise CardDAVError("DavMail photo changes require separate review.")


def country_holds(accepted, proposed):
	"""A generic Frappe country alone cannot authorise losing a more precise or unknown label."""
	holds = set()
	remaining = list(proposed)
	for old in accepted:
		if old in remaining:
			remaining.remove(old)
			continue
		raw = cstr(old.get("country")).strip()
		if not raw:
			continue
		if not pull.country_for(raw):
			holds.add("unrecognised_country_hold")
		elif pull.uk_nation(raw):
			# A unique explicit change to a different Country is representable locally.
			# Within the UK a changed location needs its nation confirmed at source.
			matches = [a for a in proposed if a["type"] == old["type"]]
			unique = len(matches) == 1 and sum(a["type"] == old["type"] for a in accepted) == 1
			new = matches[0]["country"].strip() if unique else ""
			if not new or pull.country_for(new) in (None, "United Kingdom"):
				holds.add("uk_nation_hold")
	return holds


def photo_lines(text):
	return sorted(prop.line for prop in vcard.parse_props(vcard.unfold(text)) if prop.name == "PHOTO")


def proposal_hash(text):
	lines = sorted(without_rev(vcard.unfold(text)))
	return hashlib.sha256(json.dumps(lines).encode()).hexdigest()


def recover_update(client, account, doc, pending):
	"""Read only on the DAV side. No merge, create, retry or fallback to PUT."""
	if (
		pending.contact_name != doc.name
		or pending.account != account
		or doc.carddav_account != account
		or doc.carddav_uid != pending.remote_uid
		or doc.carddav_href != pending.linked_href
		or not doc.carddav_etag
		or doc.archived
		or doc.exclude_from_address_book
	):
		raise CardDAVError("Outstanding contact update identity changed. Review required.")
	href, etag, raw = client.read_update_target(pending.requested_href, pending.remote_uid, pending.base_etag)
	check_validator(etag)
	check_location(account, doc, href)
	remote = verified_card(raw, pending.remote_uid)
	if href != pending.requested_href or etag == pending.base_etag:
		raise CardDAVError("Outstanding update unconfirmed. Review required.")
	if proposal_hash(remote.raw) != pending.proposal_hash:
		if policy.enabled(account):
			policy.queue(
				account, href, remote.uid, "Conflict", policy.difference(doc, remote), doc, remote, etag
			)
			# The durable review now owns the hold, in this same transaction.
			write_intent.finish_update(doc.name, pending.proposal_hash)
			return "review"
		raise CardDAVError("Outstanding update conflicts with remote changes. Review required.")
	card = card_from_contact(doc)
	if policy.enabled(account):
		check_outgoing_addresses(doc, card)
	if not same_update(vcard.render(card, doc.carddav_raw), remote.raw):
		raise CardDAVError("Local proposal changed after the attempted update. Review required.")
	result = accept_update(account, doc, href, etag, remote)
	write_intent.finish_update(doc.name, pending.proposal_hash)
	return result


def reconcile_update(account, contact):
	"""Operator-only bench entry point, including when account push is off."""
	with write_intent.account_transaction_isolation(), write_intent.account_lock(account):
		try:
			doc = frappe.get_doc("Contact", contact, for_update=True)
			pending = write_intent.pending_update(contact)
			settings = frappe.get_doc(policy.ACCOUNT, account)
			if not settings.enabled or not is_visible(doc, settings.owner_user):
				raise CardDAVError("Reconciliation requires an enabled account and a visible Contact.")
			if not pending or pending.account != account or policy.pending(account, contact_name=contact):
				raise CardDAVError("No eligible update intent or pending review.")
			with country_cache():
				status = recover_update(CardDAVClient(account), account, doc, pending)
			frappe.db.commit()
			return status
		except Exception:
			frappe.db.rollback()
			raise


def update_card(client, account, doc, href, text, current_etag):
	digest = proposal_hash(text)
	write_intent.reserve_update(
		account, doc.name, doc.carddav_uid, href, doc.carddav_href, current_etag, digest
	)
	result = send_update(client, account, doc, href, text, current_etag)
	write_intent.finish_update(doc.name, digest)
	return result


def send_update(client, account, doc, href, text, current_etag):
	# A failed gateway response does not tell us whether the provider saved
	# the change. Never issue a second PUT or fall back to creation.
	try:
		location, reported_etag = client.put_card(href, text, current_etag)
	except (ResourceNotFound, TransportError) as exc:
		location, reported_etag = href, None
		failure = "HTTP 404" if isinstance(exc, ResourceNotFound) else "transport failure"
	else:
		failure = None

	try:
		remote_href, remote_etag, remote_text = client.reconcile_card(location)
		remote = verified_card(remote_text, doc.carddav_uid)
		check_location(account, doc, remote_href)
		check_validator(remote_etag)
	except CardDAVError as exc:
		if failure:
			raise CardDAVError(
				f"PUT {failure}. Could not verify the outcome. Reconcile the outstanding update."
			) from exc
		raise

	if remote_etag == current_etag:
		raise CardDAVError(f"PUT {failure or 'response'}. Remote ETag unchanged. Update unconfirmed.")
	if reported_etag and reported_etag != remote_etag:
		raise CardDAVError("Contact version changed after PUT. Reconcile the outstanding update.")
	if client.davmail is True and not same_update(text, remote.raw):
		raise CardDAVError("DavMail read-back differs from the complete proposal. Review required.")
	if failure and not same_update(text, remote.raw):
		raise CardDAVError(f"PUT {failure}. Remote contents differ. Reconcile the outstanding update.")
	if policy.values(vcard.parse(text)) != policy.values(remote):
		raise CardDAVError("Contact contents differ after PUT. Reconcile the outstanding update.")
	return accept_update(account, doc, remote_href, remote_etag, remote)


def check_outgoing_addresses(doc, card):
	"""Reviewed accounts must not publish ambiguous or non-correspondence locations."""
	from davsync.carddav import address_review

	rows = [row for row in policy.address_versions(doc.name) if not row.disabled]
	if doc.address and doc.address not in {row.name for row in rows}:
		if not address_usage.commercial_preference(doc.address):
			raise CardDAVError("Review the selected address and its current Contact link before pushing.")
		commercial = frappe.get_doc("Address", doc.address, for_update=True)
		rows.append(commercial)
	# A correspondence preference is independent of ADR. Billing and shipping
	# never become personal roles, even with an explicit WORK label.
	for row in rows:
		if row.address_type in ("Billing", "Shipping"):
			if doc.carddav_raw:
				base = vcard.plain_card(vcard.parse(doc.carddav_raw))
				if (any(address_review.location(a) == pull.location_key(row) for a in base.addresses)
						or any(a not in card.addresses for a in base.addresses)):
					raise CardDAVError("Review the correspondence role of the accepted commercial address before changing the card.")
			continue
		if row.address_type not in ("Personal", "Office", "Other"):
			raise CardDAVError("Confirm the correspondence role of linked addresses before pushing.")

	groups = address_review.group(policy.comparable_addresses(card.addresses))
	if None in groups or any(len(group) > 1 for group in groups.values()):
		raise CardDAVError("Reconcile ambiguous contact address roles before pushing.")


def check_location(account, doc, href):
	if frappe.db.exists(
		"Contact", {"carddav_account": account, "carddav_href": href, "name": ["!=", doc.name]}
	):
		raise CardDAVError("Contact location is linked to a different record")


def verified_card(text, uid=None, *, allow_group=False):
	card = vcard.parse(text)
	props = vcard.parse_props(card.raw)
	kinds = [p for p in props if p.name in ("KIND", "X-ADDRESSBOOKSERVER-KIND")]
	is_group = any(p.value.strip().lower() == "group" for p in kinds)
	versions = [p.value.strip() for p in props if p.name == "VERSION"]
	if (
		not card.uid or (uid is not None and card.uid != uid)
		or (card.kind == "group" and not allow_group)
		or (is_group and (
			card.kind != "group" or any(p.value.strip().lower() != "group" for p in kinds)
			or len({p.name for p in kinds}) != len(kinds) or versions not in (["2.1"], ["3.0"], ["4.0"])
		))
		or sum(p.name == "UID" for p in props) != 1
		or props[0].line.upper() != "BEGIN:VCARD" or props[-1].line.upper() != "END:VCARD"
		or any(p.name in ("BEGIN", "END") for p in props[1:-1])
	):
		raise CardDAVError("Expected a single contact with the verified UID")
	return card


def same_update(sent, received):
	"""For uncertain writes compare the whole card, including opaque properties."""
	return bool(sent) and sorted(without_rev(vcard.unfold(sent))) == sorted(without_rev(vcard.unfold(received)))


def accept_update(account, doc, href, etag, card):
	store(
		doc,
		{
			"carddav_account": account,
			"carddav_uid": card.uid,
			"carddav_href": href,
			"carddav_etag": etag,
			"carddav_raw": card.raw,
			"carddav_synced_at": now_datetime(),
		},
	)
	return "updated"


def country_omission_only(base, current):
	"""Require every other property (including unknown fields and ADR metadata) to match."""
	if not base:
		return False
	before, after = without_rev(vcard.unfold(base)), without_rev(current)
	if len(before) != len(after):
		return False
	omitted = False
	for old, new in zip(before, after, strict=True):
		if old == new:
			continue
		left, right = vcard.parse_line(old), vcard.parse_line(new)
		if left.name != "ADR" or left.head != right.head:
			return False
		a, b = vcard.split_unescaped(left.value, ";"), vcard.split_unescaped(right.value, ";")
		if len(a) not in (6, 7) or len(b) not in (6, 7) or a[:6] != b[:6]:
			return False
		first = vcard.unescape(a[6]).strip() if len(a) == 7 else ""
		second = vcard.unescape(b[6]).strip() if len(b) == 7 else ""
		if first and second:
			return False
		default = pull.country_for("")
		if not default or pull.uk_nation(first or second) or pull.country_for(first or second) != default:
			return False
		omitted = True
	return omitted


def same_card(text, raw):
	return bool(raw) and without_rev(vcard.parse(text).raw) == without_rev(vcard.unfold(raw))


def without_rev(raw):
	return [line for line in vcard.card_lines(raw) if vcard.parse_line(line).name != "REV"]


def take_remote_only(doc, remote):
	store(doc, {"notes": vcard.no_markup(remote.note) or None})
	pull.set_photo(doc, remote, authoritative=True)


def store(doc, values):
	frappe.db.set_value("Contact", doc.name, values, update_modified=False)
	doc.update(values)


def book_path(url):
	path = urlparse(url).path
	return path if path.endswith("/") else f"{path}/"


@contextmanager
def country_cache():
	previous = frappe.flags.carddav_cache
	if previous is None:
		frappe.flags.carddav_cache = {}
	try:
		yield
	finally:
		frappe.flags.carddav_cache = previous


def card_from_contact(doc) -> vcard.Card:
	base = vcard.parse(doc.carddav_raw) if doc.carddav_raw else vcard.Card()
	card = vcard.Card(
		uid=doc.carddav_uid or base.uid,
		prefix=cstr(doc.salutation).strip(),
		suffix=cstr(doc.name_suffix).strip(),
		org=organization_name(doc),
		title=cstr(doc.designation).strip(),
		birthday=birthday(doc, base),
		emails=emails(doc, base),
		phones=phones(doc, base),
		addresses=addresses(doc, base),
	)
	card.given, card.family = names(doc, base)
	# Preserve the original spelling whenever the local field still matches
	# what the importer could store. Keep deliberate changes field-specific.
	for field in ("given", "family", "prefix", "suffix", "org", "title"):
		original = getattr(base, field)
		if getattr(card, field) == vcard.no_markup(original).strip():
			setattr(card, field, original)
	if (card.given, card.family, card.prefix, card.suffix) == (
		base.given,
		base.family,
		base.prefix,
		base.suffix,
	):
		card.fn = base.fn
	return card


def names(doc, base):
	given, family = cstr(doc.first_name).strip(), cstr(doc.last_name).strip()
	if (
		not family
		and not (base.given or base.family)
		and given in (vcard.no_markup(pull.fallback_name(base)).strip(), pull.NO_NAME)
	):
		return "", ""
	return given, family


def organization_name(doc):
	return get_adapter().organization_name(doc)


def birthday(doc, base):
	value = cstr(doc.birthday).strip()
	if not value:
		return None
	return value if BIRTHDAY.fullmatch(value) else base.birthday


def email_key(value):
	return validate_email_address(vcard.no_markup(value).strip().lower()) or ""


def phone_key(value):
	value = vcard.no_markup(value).strip()
	return (pull.normalized_phone(value) or value) if value else ""


def entry_groups(entries, key):
	groups = defaultdict(list)
	for value, label in entries:
		groups[key(value)].append((value, label))
	return groups


def check_collapsed_entries(accepted, proposed, key, kind):
	"""One local row can stand for several provider fields. Never guess which was edited."""
	remaining = Counter(proposed)
	for group in entry_groups(accepted, key).values():
		if len(group) > 1 and Counter(group) - remaining:
			raise CardDAVError(f"Ambiguous {kind} change. Review repeated entries in the address book first.")


def export_entries(accepted, local, key):
	"""Reverse import deduplication per value, including labels and original wire spelling."""
	original = entry_groups(accepted, key)
	# Empty or unrepresentable properties have no editable local row.
	result = list(original.pop("", []))
	for value, rows in entry_groups(local, key).items():
		source = original.get(value, [])
		if not source:
			result.extend((raw, label or "") for raw, label in rows)
			continue
		if len(rows) == 1 and rows[0][1] == vcard.no_markup(source[0][1]):
			# set_phones and set_emails keep the first label for a collapsed value.
			result.extend(source)
			continue
		for raw, label in rows:
			# Unparsed lines have no editable type. Consume each original once.
			match = next(
				(item for item in source if label is None or vcard.no_markup(item[1]) == label), None
			)
			if match:
				source.remove(match)
				result.append(match)
			else:
				# A label-only edit should retain the original number or email spelling.
				spelling = source[0][0] if len(source) == len(rows) == 1 else raw
				result.append((spelling, label or ""))
	return result


def emails(doc, base):
	local = [(pull.email_of(row), cstr(row.carddav_type)) for row in doc.email_ids if pull.email_of(row)]
	return export_entries(base.emails, local, email_key)


def phones(doc, base):
	local = [(cstr(row.phone).strip(), cstr(row.carddav_type)) for row in doc.phone_nos if row.phone]
	local.extend((line.strip(), None) for line in cstr(doc.phone_unparsed).splitlines() if line.strip())
	return export_entries(base.phones, local, phone_key)


def addresses(doc, base):
	linked = address_usage.linked_addresses("Contact", doc.name)
	rows = frappe.get_all(
		"Address",
		filters={"name": ("in", linked or [""]), "disabled": 0},
		fields=[
			"address_line1",
			"address_line2",
			"city",
			"state",
			"pincode",
			"country",
			"address_type",
			"carddav_type",
		],
		order_by="creation asc",
	)
	# Match against the same plain fields used on import. Only an active direct
	# link can supply an exported address, even when the accepted card has more.
	base_remote = [
		(r, pull.address_fields({k: vcard.no_markup(v) for k, v in r.items()})) for r in base.addresses
	]
	remote = [r for r in base_remote if pull.has_content(r[1])]
	result = []
	matched = set()
	for row in rows:
		if row.address_type not in ("Personal", "Office", "Other"):
			continue
		fields = crm_fields(row)
		label = cstr(row.carddav_type) or ADDRESS_LABELS.get(row.address_type, "")
		# Prefer the matching role when Home and Business share a physical location.
		same = next((r for r in remote if r[1] == fields and r[0]["type"] == label), None)
		if not same:
			same = next((r for r in remote if r[1] == fields), None)
		if same:
			remote.remove(same)
			matched.add(pull.location_key(fields))
			result.append({**same[0], "type": label})
			continue
		same_role = [r for r in remote if r[0]["type"] == label]
		keyed = next((r for r in same_role if pull.address_key(r[1]) == pull.address_key(fields)), None)
		exported = {
			"street": "\n".join(v for v in (fields["address_line1"], fields["address_line2"]) if v),
			"city": fields["city"],
			"region": fields["state"] or "",
			"postcode": fields["pincode"] or "",
			"country": country(row, keyed, same_role),
			"type": label,
		}
		if len(same_role) == 1:
			# A postcode edit must not flatten a multi-line street, trim an
			# unrelated locality or rewrite a provider's original region.
			raw, previous = same_role[0]
			if all(previous[k] == fields[k] for k in ("address_line1", "address_line2")):
				exported["street"] = raw["street"]
			for component, field in (("city", "city"), ("region", "state"), ("postcode", "pincode")):
				if previous[field] == fields[field]:
					exported[component] = raw[component]
		result.append(exported)
	# One stored location can represent more than one unchanged remote ADR. Retain
	# those extra labels on unrelated pushes only while that location is active.
	result.extend(raw for raw, fields in remote if pull.location_key(fields) in matched)
	return result + [r[0] for r in base_remote if not pull.has_content(r[1])]


def country(row, keyed, remote):
	# A resolved default may have been omitted on the wire. Preserve that spelling
	# (including an empty string) until the local country actually changes.
	if keyed and (not row.country or keyed[1]["country"] == row.country):
		raw = keyed[0].get("country") or ""
		if not pull.uk_nation(raw) or pull.location_key(keyed[1]) == pull.location_key(row):
			return raw
	for raw, fields in remote:
		if row.country and fields["country"] == row.country and pull.has_content(fields):
			if pull.uk_nation(raw.get("country")):
				# Same role alone is insufficient evidence that a new location is in the same nation.
				continue
			return raw.get("country") or ""
	return cstr(row.country)


def crm_fields(row):
	return {
		"address_line1": cstr(row.address_line1).strip(),
		"address_line2": cstr(row.address_line2).strip() or None,
		"city": cstr(row.city).strip(),
		"state": cstr(row.state).strip() or None,
		"pincode": cstr(row.pincode).strip() or None,
		"country": row.country or None,
	}
