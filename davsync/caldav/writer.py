from urllib.parse import quote, urlparse

import frappe
from frappe import _

from davsync.caldav.client import CalDAVClient
from davsync.caldav.ical import uid_key
from davsync.caldav.compose import OutgoingEvent, compose
from davsync.caldav.sync import Context, cancel_href, current_objects, forget, pull_one, refetch
from davsync.carddav.client import CardDAVError, PreconditionFailed, member_key

SCHEDULING_TTL = 3600


class ImportFailed(CardDAVError):
	"""The event is on the server, but importing it into the site failed; the next sync retries it."""

	def __init__(self, href, etag):
		super().__init__(f"Event written to {href}, but importing it failed")
		self.href = href
		self.etag = etag


def require_write(account):
	values = frappe.db.get_value(
		"CardDAV Account", account, ["calendar_write_enabled", "calendar_url", "calendar_url_changed"],
		as_dict=True, for_update=True,
	)
	if not values or not values.calendar_write_enabled:
		frappe.throw(_("Writing to the calendar is not enabled for this account."))
	if not values.calendar_url:
		frappe.throw(_("No calendar is set for this account."))
	if values.calendar_url_changed:
		raise CardDAVError("List the new calendar before writing")
	return values.calendar_url


def object_path(href):
	return urlparse(href).path


def write_event(
	account: str, event: OutgoingEvent, href: str | None = None, etag: str | None = None
) -> tuple[str, str]:
	calendar_url = require_write(account)
	href = href or object_path(f"{calendar_url}{quote(event.uid, safe='')}.ics")
	path = member_key(calendar_url, href)
	context = Context(account)
	current = context.target.current(account)
	if any(old != href and member_key(calendar_url, old) == path for old in current):
		raise CardDAVError("Use the current calendar mapping")
	context.target.check_ownership(account, href, uid_key(event.uid), current)
	text = compose(event)
	try:
		new_etag = CalDAVClient(account).put_event(href, text, etag)
	except PreconditionFailed:
		refetch(account, [href])
		raise
	outcome = pull_one(context, href, new_etag, text)
	if outcome["failed"] or outcome["limited"]:
		raise ImportFailed(href, new_etag)
	return href, new_etag


def remove_event(account: str, href: str, etag: str) -> None:
	member_key(require_write(account), href)
	row = current_objects(account).get(href)
	if not row or row.etag != etag:
		raise CardDAVError("Calendar mapping has changed")
	CalDAVClient(account).delete_event(href, etag)
	cancel_href(account, href)
	forget(account, href)


def scheduling(account: str) -> bool:
	key = f"davsync:scheduling:{account}"
	cached = frappe.cache.get_value(key)
	if cached is None:
		cached = int(CalDAVClient(account).supports_scheduling())
		frappe.cache.set_value(key, cached, expires_in_sec=SCHEDULING_TTL)
	return bool(cached)
