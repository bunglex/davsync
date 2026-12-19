"""Durable protection against ambiguous CardDAV writes."""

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


def has_unresolved(account):
	"""Check for unfinished remote writes using a fresh transaction."""
	with independent_database() as db:
		rows = db.sql(
			"""SELECT name FROM `tabCardDAV Write Intent`
			WHERE account = %s
			AND status IN ('Pending', 'Uncertain')
			LIMIT 1""",
			(account,),
		)
		if rows:
			return True
		return bool(
			db.sql("SELECT name FROM `tabCardDAV Update Intent` WHERE account=%s LIMIT 1", (account,))
		)


@contextmanager
def account_lock(account, timeout=30):
	"""Serialise CardDAV operations for a single account."""
	key = hashlib.sha256(
		f"{frappe.local.site}:{account}".encode()
	).hexdigest()

	acquired = frappe.db.sql(
		"SELECT GET_LOCK(%s, %s)",
		(key, timeout),
	)[0][0]

	if acquired != 1:
		raise CardDAVError(
			"Another CardDAV operation is in progress"
		)

	try:
		yield
	finally:
		frappe.db.sql(
			"SELECT RELEASE_LOCK(%s)",
			(key,),
		)


def acquire_account_lock_for_transaction(account, timeout=30):
        """Hold the account lock until the current transaction settles."""
        key = hashlib.sha256(
                f"{frappe.local.site}:{account}".encode()
        ).hexdigest()

        acquired = frappe.db.sql(
                "SELECT GET_LOCK(%s, %s)",
                (key, timeout),
        )[0][0]

        if acquired != 1:
                raise CardDAVError(
                        "Another CardDAV operation is in progress"
                )

        def release():
                frappe.db.sql(
                        "SELECT RELEASE_LOCK(%s)",
                        (key,),
                )

        frappe.db.after_commit.add(release)
        frappe.db.after_rollback.add(release)


@contextmanager
def account_transaction_isolation():
	"""Use fresh committed reads within an owned account transaction."""
	db = frappe.db

	original = db.sql("SELECT @@SESSION.tx_isolation")[0][0]
	original = original.upper().replace("-", " ")

	allowed = {
		"READ UNCOMMITTED",
		"READ COMMITTED",
		"REPEATABLE READ",
		"SERIALIZABLE",
	}

	if original not in allowed:
		raise CardDAVError("Unsupported transaction isolation")

	if (
		db.transaction_writes
		or len(db.before_commit)
		or len(db.after_commit)
		or len(db.before_rollback)
		or len(db.after_rollback)
		or db._disable_transaction_control
		or getattr(db, "in_read_only_transaction", False)
		or frappe.flags.read_only
	):
		raise CardDAVError(
			"CardDAV operation requires a clean transaction"
		)

	if not hasattr(db, "in_read_only_transaction"):
		# Older v16 has begin(read_only=True) but no tracking flag. MariaDB's
		# session tx_read_only misses a transaction-specific READ ONLY. A
		# locking read with an empty result checks it without locking any rows.
		try:
			db.sql("SELECT name FROM `tabCardDAV Write Intent` WHERE 1=0 FOR UPDATE")
		except frappe.InReadOnlyMode as exc:
			raise CardDAVError("CardDAV operation requires a clean transaction") from exc

	if original == "READ COMMITTED":
		yield
		return

	try:
		db.sql(
			"SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED"
		)
		db.rollback()
		yield
	finally:
		db.sql(
			f"SET SESSION TRANSACTION ISOLATION LEVEL {original}"
		)
		db.rollback()


@contextmanager
def account_operation(account):
	"""Protect a complete CardDAV account transaction."""
	with account_transaction_isolation():
		with account_lock(account):
			try:
				if has_unresolved(account):
					raise CardDAVError(
						"Account has an unresolved contact write. "
						"Reconcile it before continuing synchronisation."
					)
				yield
				frappe.db.commit()
			except Exception:
				frappe.db.rollback()
				raise


def pending_update(contact):
	"""Always check the durable state, even after local rollback or cache expiry."""
	with independent_database() as db:
		rows = db.sql(
			"""SELECT account, contact_name, remote_uid, requested_href, linked_href, base_etag, proposal_hash
			FROM `tabCardDAV Update Intent` WHERE name=%s""",
			(intent_name(contact),),
			as_dict=True,
		)
	return rows[0] if rows else None


def reserve_update(account, contact, uid, href, linked_href, etag, digest):
	"""A unique insert, never an upsert. A second sender must fail before PUT."""
	with independent_database() as db:
		db.sql(
			"""INSERT INTO `tabCardDAV Update Intent`
			(name, creation, modified, owner, modified_by, docstatus, idx,
			account, contact_name, remote_uid, requested_href, linked_href, base_etag, proposal_hash)
			VALUES (%s,NOW(),NOW(),'Administrator','Administrator',0,0,%s,%s,%s,%s,%s,%s,%s)""",
			(intent_name(contact), account, contact, uid, href, linked_href, etag, digest),
		)


def finish_update(contact, digest):
	"""Only remove the hold in the transaction accepting the verified card."""
	frappe.db.sql(
		"DELETE FROM `tabCardDAV Update Intent` WHERE name=%s AND proposal_hash=%s",
		(intent_name(contact), digest),
	)
