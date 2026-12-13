"""Durable protection against ambiguous CardDAV creations."""

import hashlib
from contextlib import contextmanager

import frappe
from frappe.database import get_db

from davsync.carddav.client import CardDAVError


DOCTYPE = "CardDAV Write Intent"


def intent_name(contact):
	return hashlib.sha256(contact.encode()).hexdigest()


@contextmanager
def independent_database():
	"""Use a separate transaction for remote write bookkeeping."""
	conf = frappe.conf

	if conf.db_type != "mariadb":
		raise CardDAVError(
			"Persistent CardDAV write protection requires MariaDB"
		)

	db = get_db(
		socket=conf.db_socket,
		host=conf.db_host,
		port=conf.db_port,
		user=conf.db_user or conf.db_name,
		password=conf.db_password,
		cur_db_name=conf.db_name,
	)

	try:
		yield db
		db.commit()
	except Exception:
		db.rollback()
		raise
	finally:
		db.close()


def reserve(account, contact, uid, href):
	"""Persist a creation reservation before sending a PUT."""
	name = intent_name(contact)

	with independent_database() as db:
		db.sql(
			"""INSERT INTO `tabCardDAV Write Intent`
			(name, creation, modified, owner, modified_by,
			 docstatus, idx, account, contact_name,
			 provisional_uid, requested_href, status)
			VALUES
			(%s, NOW(), NOW(), 'Administrator', 'Administrator',
			 0, 0, %s, %s, %s, %s, 'Pending')""",
			(name, account, contact, uid, href),
		)

	return name


def record_location(name, href):
	"""Retain the location reported by the remote server."""
	with independent_database() as db:
		db.sql(
			"""UPDATE `tabCardDAV Write Intent`
			SET returned_href = %s, modified = NOW()
			WHERE name = %s AND status = 'Pending'""",
			(href, name),
		)


def mark_uncertain(name, error):
	"""Keep an unresolved attempt blocked from another creation."""
	with independent_database() as db:
		db.sql(
			"""UPDATE `tabCardDAV Write Intent`
			SET status = 'Uncertain',
			    last_error = %s, modified = NOW()
			WHERE name = %s AND status = 'Pending'""",
			(type(error).__name__, name),
		)


def complete(name):
	"""Complete the reservation in the contact's transaction."""
	frappe.db.sql(
		"""UPDATE `tabCardDAV Write Intent`
		SET status = 'Reconciled',
		    last_error = NULL, modified = NOW()
		WHERE name = %s
		AND status IN ('Pending', 'Uncertain')""",
		(name,),
	)
