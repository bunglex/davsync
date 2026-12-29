import glob
import re
from fnmatch import fnmatchcase

import frappe
from frappe.utils import cstr

from davsync.caldav.ical import uid_key


def normalize(email):
	return cstr(email).strip().lower()


def exact_pattern(email):
	"""A pattern matching only this address, even when it contains glob characters."""
	return glob.escape(normalize(email))


def series_uid(key):
	# Only our generated occurrence suffix belongs to the series separator.
	return re.sub(r"::[0-9]{8}T[0-9]{6}$", "", cstr(key))


def ignored_uids(account):
	return {uid_key(uid) for uid in frappe.get_all("Ignored Calendar Event", filters={"account": account}, pluck="uid")}


def attendee_patterns(account):
	return frappe.get_all(
		"Ignored Attendee",
		filters={"parenttype": "CardDAV Account", "parent": account},
		pluck="pattern",
		order_by="idx asc",
	)


def is_ignored_attendee(email, patterns):
	email = normalize(email)
	return any(fnmatchcase(email, normalize(pattern)) for pattern in patterns)
