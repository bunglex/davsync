import hashlib
import json
import re
import uuid
from collections import Counter, defaultdict
from contextlib import contextmanager
from itertools import islice
from urllib.parse import urlparse

import frappe
from frappe.utils import add_to_date, cstr, now_datetime, validate_email_address
from frappe.utils.background_jobs import is_job_enqueued

from davsync.carddav import address_usage, policy, pull, vcard, write_intent
from davsync.carddav.adapter import get_adapter
from davsync.carddav.client import (
	CardDAVClient,
	CardDAVError,
	PreconditionFailed,
	ResourceNotFound,
	TransportError,
	check_validator,
)

MAX_PUSH_PASSES = 3
MAX_PENDING_PUSHES = 100
ADDRESS_LABELS = {"Personal": "home", "Office": "work"}
BIRTHDAY = re.compile(r"\d{4}-\d{2}-\d{2}|--\d{2}-\d{2}")
JOB = "davsync.carddav.push"
FAILED_BACKOFF_SECONDS = 3600
NEW_CONTACT_DELAY_MINUTES = 10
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


def enqueue_contact_push(doc, method=None) -> None:
	if frappe.flags.in_carddav_pull:
		return
	if method == "on_trash":
		if doc.carddav_account and write_intent.pending_update(doc.name):
			frappe.throw(frappe._("Reconcile the pending CardDAV update before deleting this contact."))
		if (
			doc.carddav_account
			and policy.enabled(doc.carddav_account)
			and policy.held(doc.carddav_account, doc.name)
		):
			frappe.throw(frappe._("Resolve pending CardDAV changes before deleting this contact."))
		enqueue_delete(doc)
	elif push_accounts():
		enqueue_push(doc.name)


def enqueue_push(contact):
	frappe.db.after_commit.add(lambda: frappe.cache.set_value(dirty_key(contact), 1, expires_in_sec=3600))
	frappe.enqueue(
		f"{JOB}.run_push",
		queue="short",
		job_id=push_job(contact),
		deduplicate=True,
		enqueue_after_commit=True,
		contact=contact,
	)


def enqueue_delete(doc):
	if not (doc.carddav_account and doc.carddav_href and doc.carddav_etag):
		return
	frappe.enqueue(
		f"{JOB}.run_delete",
		queue="short",
		job_id=f"carddav-delete-{doc.name}",
		deduplicate=True,
		enqueue_after_commit=True,
		contact=doc.name,
		account=doc.carddav_account,
		href=doc.carddav_href,
		etag=doc.carddav_etag,
	)


def on_address_update(doc, method=None) -> None:
	if frappe.flags.in_carddav_pull or not push_accounts():
		return
	links = doc.get("links") or []
	history = address_usage.former_links(links)
	for link in links:
		if link.link_doctype == "Contact" and link.link_name and link.name not in history:
			enqueue_push(link.link_name)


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



def run_delete(contact, account, href, etag) -> None:
	with write_intent.account_operation(account):
		return _run_delete(contact, account, href, etag)


def _run_delete(contact, account, href, etag) -> None:
	if policy.enabled(account) and policy.held(account, contact):
		return
	if not frappe.db.get_value("CardDAV Account", account, "enabled") or not frappe.db.get_value(
		"CardDAV Account", account, "push_enabled"
	):
		return
	try:
		delete_card(CardDAVClient(account), account, href, etag)
	except PreconditionFailed:
		log_conflict(contact, href)
	except Exception as exc:
		log_failure(contact, exc)


class MassDeleteBlocked(Exception):
	pass


def delete_card(client, account, href, etag):
	"""Delete one card; never without If-Match, and never more than MASS_DELETE_COUNT an hour."""
	allow_delete(account)
	client.delete(href, etag)


def allow_delete(account):
	key = frappe.cache.make_key(f"carddav-deletes:{account}")
	count = frappe.cache.incrby(key, 1)
	if count == 1:
		frappe.cache.expire(key, MASS_DELETE_WINDOW_SECONDS)
	if count <= MASS_DELETE_COUNT:
		return
	message = frappe._(
		"Push was switched off: more than {0} cards would be deleted within an hour. Check the archived and"
		" deleted contacts, then switch push on again."
	).format(MASS_DELETE_COUNT)
	if frappe.db.get_value("CardDAV Account", account, "push_enabled"):
		frappe.db.set_value("CardDAV Account", account, {"push_enabled": 0, "last_error": message})
		frappe.log_error(
			title="CardDAV mass delete blocked",
			message=message,
			reference_doctype="CardDAV Account",
			reference_name=account,
		)
	raise MassDeleteBlocked(message)


def log_conflict(contact, href):
	frappe.log_error(
		title=f"CardDAV delete conflict: {contact}",
		message=f"{href} changed on the server since the last sync and was kept.",
		reference_doctype="Contact",
		reference_name=contact,
	)


def account_for(contact):
	if not frappe.db.exists("Contact", contact):
		return None
	doc = frappe.get_doc("Contact", contact)
	if doc.carddav_account:
		return doc.carddav_account
	return next((a.name for a in push_accounts() if is_visible(doc, a.owner_user)), None)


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
	settings = settings or can_push(account)
	if not settings:
		return "skipped"
	doc = frappe.get_doc("Contact", contact, for_update=True)
	if doc.carddav_account and doc.carddav_account != account:
		return "skipped"
	if policy.enabled(account) and policy.held(account, contact, bool(doc.carddav_href)):
		return "review"
	status = sync_card(doc, account, settings, client)
	if status == "skipped":
		store(doc, {"carddav_synced_at": now_datetime()})
	frappe.cache.delete_value(failed_key(contact))
	return status


def sync_card(doc, account, settings, client):
	if (
		doc.exclude_from_address_book or doc.archived or not is_visible(doc, settings.owner_user)
	) and write_intent.pending_update(doc.name):
		raise CardDAVError("Resolve the outstanding contact update before unlinking or deleting.")
	if doc.exclude_from_address_book:
		return exclude_card(doc, account, client)
	if doc.archived:
		return remove_card(doc, account, client, unlink=False, status="deleted")
	if not is_visible(doc, settings.owner_user):
		if not doc.carddav_href:
			return "skipped"
		store(doc, {**dict.fromkeys(UNLINK_FIELDS), "carddav_synced_at": now_datetime()})
		return "unlinked"
	if not doc.carddav_href:
		current = frappe.db.get_value("Contact", doc.name, UNLINK_FIELDS, as_dict=True, for_update=True)
		if not current or (current.carddav_account and current.carddav_account != account):
			raise CardDAVError("Contact account changed during push")
		doc.update(current)
	with country_cache():
		return write_card(client or CardDAVClient(account), account, doc, settings.address_book_url)


def exclude_card(doc, account, client):
	return remove_card(doc, account, client, unlink=True, status="excluded")


def remove_card(doc, account, client, unlink, status):
	deletable = bool(doc.carddav_href and doc.carddav_etag)
	linked = bool(doc.carddav_href or doc.carddav_uid)
	if not deletable and not (unlink and linked):
		return "skipped" if not unlink else status
	if deletable and doc.carddav_account != account:
		return "skipped"
	if deletable:
		client = client or CardDAVClient(account)
		try:
			delete_card(client, account, doc.carddav_href, doc.carddav_etag)
		except PreconditionFailed:
			if policy.enabled(account):
				raise
			return keep_changed_card(doc, client)
	cleared = dict.fromkeys(UNLINK_FIELDS) if unlink else {"carddav_etag": None}
	store(doc, {**cleared, "carddav_synced_at": now_datetime()})
	return status


def keep_changed_card(doc, client):
	"""The card changed on the server after our last sync: keep it and let the next pull bring it in."""
	log_conflict(doc.name, doc.carddav_href)
	fetched = client.multiget([doc.carddav_href])
	etag = fetched[0][1] if fetched else None
	store(doc, {"carddav_etag": etag, "carddav_synced_at": now_datetime()})
	return "conflict"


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
			push_contact(account, contact, settings, client)
		except Exception as exc:
			frappe.db.rollback()
			log_failure(contact, exc)
			stop_batch_if_unresolved(account, exc)
		frappe.db.commit()


def pending_contacts(account, owner):
	rows = frappe.db.sql(
		f"""select name, ifnull(carddav_href, '') = '' as hrefless from `tabContact`
		where (carddav_synced_at is null
			or modified > carddav_synced_at + interval {pull.PENDING_SLACK_SECONDS} second)
		and ((carddav_account = %(account)s and ifnull(carddav_href, '') != '')
			or (%(new_allowed)s and archived = 0 and exclude_from_address_book = 0 and ifnull(carddav_href, '') = ''
				and ifnull(carddav_account, '') in ('', %(account)s)
				and modified < %(cutoff)s
				and {get_adapter().visible_condition(owner)}))
		order by ifnull(carddav_href, '') = '', modified asc""",
		{
			"account": account,
			"new_allowed": int(pull_completed(account)),
			"cutoff": add_to_date(now_datetime(), minutes=-NEW_CONTACT_DELAY_MINUTES),
		},
		as_dict=True,
	)
	blocked = set()
	candidates = set()
	if policy.enabled(account):
		for change in frappe.get_all(
			policy.REVIEW,
			filters=dict(account=account, status="Pending"),
			fields=["contact_name", "reason", "changes"],
		):
			if change.contact_name:
				blocked.add(change.contact_name)
			elif change.reason == "Possible duplicate":
				candidates.update(json.loads(change.changes)["candidates"])
	due = (
		row.name
		for row in rows
		if row.name not in blocked
		and not (row.hrefless and row.name in candidates)
		and not frappe.cache.get_value(failed_key(row.name))
		and not (row.hrefless and is_job_enqueued(push_job(row.name)))
	)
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
		filters={"archived": 0},
		fields=["name", "exclude_from_address_book", "carddav_href"],
		order_by="creation asc",
	)
	for row in contacts:
		if row.exclude_from_address_book and not row.carddav_href:
			continue
		contact = row.name
		try:
			status = push_contact(account, contact, settings, client)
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



def create_card(client, account, doc, href, card, text):
	"""Create once, then reconcile the server-assigned identity."""
	intent = write_intent.reserve(
		account, doc.name, card.uid, href
	)

	try:
		location, _etag = client.put_card(href, text, None)
		write_intent.record_location(intent, location)

		remote_href, remote_etag, remote_text = (
			client.reconcile_card(location)
		)
		remote = vcard.parse(remote_text)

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
		if doc.carddav_uid or doc.carddav_etag or doc.carddav_raw:
			raise CardDAVError("Incomplete contact link. Reconcile before creating a contact.")
		new = str(uuid.uuid4()).upper()
		card.uid = card.uid or new
		href = f"{book_path(book_url)}{new}.vcf"
	text = vcard.render(card, doc.carddav_raw or "")
	if doc.carddav_href and doc.carddav_etag and same_card(text, doc.carddav_raw):
		store(doc, {"carddav_synced_at": now_datetime()})
		return "unchanged"
	managed = policy.enabled(account)
	if managed:
		check_outgoing_addresses(doc, card)
	if not doc.carddav_href:
		return create_card(client, account, doc, href, card, text)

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
		raise CardDAVError("Reconcile the selected address and its current Contact link before pushing.")
	if any(not row.carddav_type and row.address_type not in ("Personal", "Office", "Other") for row in rows):
		raise CardDAVError("Confirm the correspondence role of linked addresses before pushing.")
	groups = address_review.group(policy.comparable_addresses(card.addresses))
	if None in groups or any(len(group) > 1 for group in groups.values()):
		raise CardDAVError("Reconcile ambiguous contact address roles before pushing.")


def check_location(account, doc, href):
	if frappe.db.exists(
		"Contact", {"carddav_account": account, "carddav_href": href, "name": ["!=", doc.name]}
	):
		raise CardDAVError("Contact location is linked to a different record")


def verified_card(text, uid):
	card = vcard.parse(text)
	props = vcard.parse_props(card.raw)
	if (
		card.uid != uid
		or card.kind == "group"
		or sum(p.name == "UID" for p in props) != 1
		or [(p.name, p.value.upper()) for p in props if p.name in ("BEGIN", "END")]
		!= [("BEGIN", "VCARD"), ("END", "VCARD")]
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
