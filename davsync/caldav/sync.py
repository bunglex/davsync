from collections import Counter
from functools import partial
from zoneinfo import ZoneInfo

import frappe
from frappe import _
from frappe.utils import add_days, cstr, get_datetime, get_system_timezone, now_datetime, today

from davsync.caldav import ical
from davsync.caldav.client import CalDAVClient
from davsync.caldav.ignores import (
	attendee_patterns,
	ignored_uids,
	is_ignored_attendee,
	normalize,
	series_uid,
)
from davsync.caldav.target import get_target
from davsync.carddav.client import CardDAVError, checked_downloads, index_listing, member_key, member_url
from davsync.carddav.pull import failure_trace, is_mass_archive, job_running
from davsync.guard import trusted
from davsync.settings import self_emails as configured_self_emails
from davsync.settings import sync_due, sync_interval

SAVEPOINT = "caldav_object"
RUN_SAVEPOINT = "caldav_run"
HORIZON_DAYS = 90
COUNTS = ("created", "linked", "updated", "cancelled", "skipped", "failed")
LONG_JOBS = ("calendar-sync", "calendar-import")
TITLE_LENGTH = 140
LOCATION_LENGTH = 140
URL_LENGTH = 1000


class Context:
	def __init__(self, account, current=None):
		values = frappe.db.get_value(
			"CardDAV Account",
			account,
			["owner_user", "calendar_since", "calendar_organizer_email", "calendar_import_all"],
			as_dict=True,
		)
		self.account = account
		self.target = get_target().bind(account, current_objects(account) if current is None else current)
		self.moves = {}
		self.owner = values.owner_user
		self.tz = ZoneInfo(get_system_timezone())
		self.since = get_datetime(values.calendar_since or "2000-01-01")
		self.until = get_datetime(add_days(today(), HORIZON_DAYS))
		self.own = self_emails(values.owner_user) | {normalize(values.calendar_organizer_email or "")} - {""}
		self.patterns = attendee_patterns(account)
		self.ignored = ignored_uids(account)
		self.import_all = bool(values.calendar_import_all)


def self_emails(owner):
	own = {normalize(e) for e in configured_self_emails()}
	if owner:
		own.add(normalize(frappe.db.get_value("User", owner, "email") or owner))
	return own - {""}


def calendar_accounts():
	return frappe.get_all(
		"CardDAV Account",
		filters={"calendar_enabled": 1, "calendar_url": ("is", "set")},
		pluck="name",
		order_by="creation asc",
	)


def sync_all() -> None:
	if not sync_due("calendar"):
		return
	for account in calendar_accounts():
		if not job_running(account, LONG_JOBS):
			run_pull(account)
			frappe.db.commit()


def refresh_all() -> None:
	for account in calendar_accounts():
		if not job_running(account, LONG_JOBS):
			run_pull(account, refresh=True)
			frappe.db.commit()


def run_pull(account, initial=False, refresh=False):
	frappe.db.savepoint(RUN_SAVEPOINT)
	try:
		counts = refresh_recurring(account) if refresh else pull(account, initial)
	except Exception as exc:
		frappe.db.rollback(save_point=RUN_SAVEPOINT)
		record_error(account, exc)
		return False
	frappe.db.set_value("CardDAV Account", account, "calendar_last_result", result_summary(counts))
	return True


def record_error(account, exc):
	from frappe.utils.password import get_decrypted_password

	frappe.log_error(
		title="Calendar sync failed",
		message=failure_trace(exc),
		reference_doctype="CardDAV Account",
		reference_name=account,
	)
	message = f"{type(exc).__name__}: {exc}"
	secret = get_decrypted_password("CardDAV Account", account, "app_password", raise_exception=False)
	if secret:
		message = message.replace(secret, "***")
	frappe.db.set_value("CardDAV Account", account, "calendar_last_error", message[:500])


def result_summary(counts):
	summary = _("Created {0}, linked {1}, updated {2}, cancelled {3}, skipped {4}, failed {5}.").format(
		*(counts[key] for key in COUNTS)
	)
	if counts["limited"]:
		summary += " " + _("{0} objects exceed the limits for recurring events; see Error Log.").format(
			counts["limited"]
		)
	return summary


def known_objects(account):
	rows = frappe.get_all(
		"Calendar Object", filters={"account": account}, fields=["href", "etag", "failed", "skipped"]
	)
	known = {row.href: row for row in rows}
	if len(known) != len(rows):
		raise CardDAVError("Ambiguous calendar mapping")
	return known


def current_objects(account):
	"""A pending collection switch invalidates every old mapping, including relative URLs."""
	if frappe.db.get_value("CardDAV Account", account, "calendar_url_changed", for_update=True):
		return {}
	return known_objects(account)


def remember(account, href, etag, failed=False, error=None):
	values = {"etag": etag, "failed": int(failed), "skipped": int(bool(error)), "error": error}
	name = frappe.db.get_value("Calendar Object", {"account": account, "href": href})
	if name:
		frappe.db.set_value("Calendar Object", name, values)
	else:
		frappe.get_doc({"doctype": "Calendar Object", "account": account, "href": href, **values}).insert(
			ignore_permissions=True
		)


def forget(account, href):
	frappe.db.delete("Calendar Object", {"account": account, "href": href})


def needs_fetch(href, etag, known, fresh):
	row = known.get(href)
	if row and row.skipped and etag and row.etag == etag:
		return False
	if fresh or not etag or not row:
		return True
	return row.etag != etag or bool(row.failed)


def validate_calendar(text, tz):
	"""An incomplete VEVENT must never become an empty set of occurrences."""
	lines = [line.strip().upper() for line in ical.unfold(text).splitlines() if line.strip()]
	events = ical.components(text, "VEVENT")
	if (not events or lines[0] != "BEGIN:VCALENDAR" or lines[-1] != "END:VCALENDAR"
			or lines.count("BEGIN:VCALENDAR") != 1 or lines.count("END:VCALENDAR") != 1
			or lines.count("BEGIN:VEVENT") != len(events) or lines.count("END:VEVENT") != len(events)):
		raise CardDAVError("Incomplete calendar object")
	uids, occurrences = set(), set()
	for event in events:
		props = [ical.parse_line(line) for line in event]
		ids = [p.value.strip() for p in props if p.name == "UID"]
		if len(ids) != 1 or not ids[0]:
			raise CardDAVError("Incomplete calendar event")
		uids.add(ids[0])
		dates = {}
		for prop in props:
			if prop.name not in ("DTSTART", "DTEND", "RECURRENCE-ID"):
				continue
			try:
				value, = ical.parse_times(prop, tz)
			except (ValueError, OverflowError):
				raise CardDAVError("Invalid calendar event time") from None
			if prop.name in dates:
				raise CardDAVError("Duplicate calendar event time")
			dates[prop.name] = value
		occurrence = dates.get("RECURRENCE-ID")
		if "DTSTART" not in dates or occurrence in occurrences:
			raise CardDAVError("Missing start or duplicate calendar occurrence")
		occurrences.add(occurrence)
	if len(uids) != 1:
		raise CardDAVError("Ambiguous calendar object")
	return uids.pop()


def download_objects(client, url, expected, context, retained, known):
	"""Resolve ownership of the entire batch before changing an Event or mapping."""
	key = partial(member_key, url)
	hrefs = [href for href, _etag in expected.values()]
	cards = checked_downloads(key, expected, client.multiget(hrefs) if hrefs else [])
	target, account = context.target, context.account
	current = target.current(account)
	by_path = {key(href): href for href in current}
	if len(by_path) != len(current):
		raise CardDAVError("Ambiguous calendar mapping")
	uids, resolved = set(), []
	for href, etag, text in cards:
		uid = ical.uid_key(validate_calendar(text, context.tz))
		if uid in uids:
			raise CardDAVError("Duplicate calendar object UID")
		uids.add(uid)
		if key(href) in by_path:
			href = by_path[key(href)]
		elif href in known or target.stored_at(account, href):
			# A relative name may belong to a retained Event from another calendar.
			href = member_url(url, href)
			if href in known:
				raise CardDAVError("Ambiguous calendar filename")
		previous = target.check_ownership(account, href, uid, retained)
		if previous != href:
			context.moves[href] = previous
		resolved.append((href, etag, text))
	return resolved


def pull(account: str, initial: bool = False) -> Counter:
	settings = frappe.db.get_value(
		"CardDAV Account",
		account,
		["calendar_sync_token", "calendar_fresh", "calendar_url_changed", "calendar_url"],
		as_dict=True, for_update=True,
	)
	client = CalDAVClient(account)
	fresh = initial or bool(settings.calendar_fresh or settings.calendar_url_changed)
	changed, deleted, new_token, full = client.sync(None if fresh else settings.calendar_sync_token or None)
	if (fresh and not full) or (full and deleted):
		raise CardDAVError("Expected a complete calendar listing")
	key = partial(member_key, settings.calendar_url)
	listed, gone = index_listing(key, changed, deleted)
	known = known_objects(account)
	# A switched calendar has its own namespace. Never fetch or cancel old URLs
	# against the new collection, even for objects flagged for a forced refresh.
	by_path = {} if settings.calendar_url_changed else {key(h): row for h, row in known.items()}
	if not settings.calendar_url_changed and len(by_path) != len(known):
		raise CardDAVError("Ambiguous calendar mapping")
	todo = {
		path: (href, etag) for path, (href, etag) in listed.items()
		if needs_fetch(path, etag, by_path, fresh)
	}
	counts = Counter(skipped=len(changed) - len(todo))
	if not full:
		for path, row in by_path.items():
			if (row.failed or not row.etag) and path not in listed and path not in gone:
				todo[path] = (row.href, None)
	context = Context(account, (row.href for row in by_path.values()))
	retained = {row.href for path, row in by_path.items() if path not in gone and (not full or path in listed)}
	cards = download_objects(client, settings.calendar_url, todo, context, retained, known)
	mapped = set()
	if settings.calendar_url_changed:
		frappe.db.savepoint("caldav_switch")
	for href, etag, text in cards:
		mapped.add(href)
		counts.update(pull_one(context, href, etag, text))
	blocking, notes = [], []
	if counts["failed"]:
		if settings.calendar_url_changed:
			frappe.db.rollback(save_point="caldav_switch")
			counts = Counter(failed=counts["failed"])
		blocking.append(_("{0} calendar objects could not be synced; see Error Log.").format(counts["failed"]))
	if full and not blocking:
		missing = by_path.keys() - listed.keys()
		if settings.calendar_url_changed:
			old = known.keys() - mapped
			for href in old:
				forget(account, href)
			if old:
				notes.append(
					_("Calendar changed: {0} appointments of the previous calendar were kept.").format(len(old))
				)
		elif is_mass_archive(len(missing), len(known)):
			blocking.append(_("Full listing would cancel {0} appointments — skipped.").format(len(missing)))
		else:
			gone |= missing
	values = {"calendar_last_error": " ".join(blocking + notes)}
	if not blocking:
		for path in gone:
			if row := by_path.get(path):
				counts["cancelled"] += cancel_href(account, row.href, context.target)
				forget(account, row.href)
		values.update(
			calendar_sync_token=new_token,
			calendar_last_sync=now_datetime(),
			calendar_fresh=0,
			calendar_url_changed=0,
		)
	frappe.db.set_value("CardDAV Account", account, values)
	return counts


def refresh_recurring(account):
	# Old Events survive switching calendars. Only current mappings can
	# authorise a fetch, and only after the new collection has been listed.
	known = current_objects(account)
	if not known:
		return Counter()
	hrefs = set(get_target().recurring_hrefs(account))
	return refetch(account, [href for href, row in known.items() if row.failed or href in hrefs])


def refetch(account, hrefs):
	counts = Counter()
	if not hrefs:
		return counts
	known = current_objects(account)
	if not set(hrefs) <= known.keys():
		raise CardDAVError("Calendar object is not in the current collection")
	url = frappe.db.get_value("CardDAV Account", account, "calendar_url")
	key = partial(member_key, url)
	expected = {}
	for href in hrefs:
		expected.setdefault(key(href), (href, None))
	context = Context(account, known)
	for href, etag, text in download_objects(CalDAVClient(account), url, expected, context, known.keys(), known):
		counts.update(pull_one(context, href, etag, text))
	return counts


def pull_one(context, href, etag, text):
	moving = href in context.moves
	frappe.db.savepoint(SAVEPOINT)
	try:
		events = ical.parse(text, context.tz, context.since, context.until)
		with trusted():
			outcomes = apply_object(context, href, etag, events)
	except ical.UnsupportedEvent as exc:
		frappe.db.rollback(save_point=SAVEPOINT)
		frappe.log_error(
			title=f"CalDAV event skipped: {href}",
			message=str(exc),
			reference_doctype="CardDAV Account",
			reference_name=context.account,
		)
		if moving:
			# The source is still authoritative. Hold its deletion and the checkpoint,
			# and never cache the destination as skipped on the next listing.
			return Counter(limited=1, failed=1)
		remember(context.account, href, etag, error=str(exc)[:500])
		return Counter(limited=1)
	except Exception as exc:
		frappe.db.rollback(save_point=SAVEPOINT)
		frappe.clear_messages()
		previous = frappe.db.get_value(
			"Calendar Object", {"account": context.account, "href": href}, ["etag", "failed"], as_dict=True
		)
		if not (previous and previous.failed and previous.etag == etag):
			frappe.log_error(
				title=f"CalDAV event failed: {href}",
				message=failure_trace(exc),
				reference_doctype="CardDAV Account",
				reference_name=context.account,
			)
		if not moving:
			remember(context.account, href, etag, failed=True)
		return Counter(failed=1)
	remember(context.account, href, etag)
	frappe.db.release_savepoint(SAVEPOINT)
	return outcomes


def apply_object(context, href, etag, events):
	target = context.target
	previous = context.moves.get(href, href)
	existing = target.existing(context.account, previous)
	outcomes, seen = Counter(), set()
	for event in events:
		name = existing.get(event.key) or target.find(context.account, event.key)
		if series_uid(event.key) in context.ignored and not (name and target.is_protected(name)):
			seen.add(event.key)
			outcomes["skipped"] += 1
			continue
		if declined_by_owner(event, context):
			event.status = "CANCELLED"
		people = participants_of(event, context)
		if name:
			seen.add(event.key)
		elif not (people or context.import_all) or event.cancelled or event.start < context.since:
			outcomes["skipped"] += 1
			continue
		outcomes[target.upsert(context, href, etag, event, people or None, name)] += 1
	for key, name in existing.items():
		if key not in seen:
			outcomes["cancelled"] += target.cancel(name)
	if previous != href:
		target.finish_move(context.account, previous, href)
	return outcomes


def declined_by_owner(event, context):
	return any(a.email in context.own and a.partstat == "DECLINED" for a in event.attendees)


def participants_of(event, context):
	people = {}
	for person in [*event.attendees, *([event.organizer] if event.organizer else [])]:
		if person.email not in context.own and not is_ignored_attendee(person.email, context.patterns):
			people.setdefault(person.email, person)
	return list(people.values())


def fit(value, length):
	return cstr(value).strip()[:length]


def meeting_link(event):
	for value in (event.url, event.location):
		if cstr(value).lower().startswith(("https://", "http://")) and len(value) <= URL_LENGTH:
			return value
	return ""


def cancel_href(account, href, target=None):
	target = target or get_target()
	return sum(target.cancel(name) for name in target.existing(account, href).values())


def request_refetch(account, hrefs):
	"""Clear the etags so the next calendar sync fetches the objects again."""
	current = current_objects(account)
	for href in set(hrefs) & current.keys():
		frappe.db.set_value("Calendar Object", {"account": account, "href": href}, "etag", None)


def refetch_note(account):
	if frappe.db.get_value("CardDAV Account", account, "calendar_enabled"):
		return _("The calendar data is refreshed with the next calendar sync (within {0} min).").format(
			sync_interval("calendar")
		)
	return _("The calendar sync is disabled; the calendar data is refreshed once it is enabled.")
