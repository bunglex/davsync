"""Compare the Contact link data and schema across a maintenance-mode migration."""

import argparse
import hashlib
import json
import sys

import frappe

from davsync.install import CONTACT_INDEX, CONTACT_LENGTHS


def report(*args):
	print(*args, file=sys.stderr)


def require(condition, reason):
	if not condition:
		raise SystemExit("STOP. " + reason)


def check(args):
	sql = frappe.db.sql
	require(frappe.conf.maintenance_mode, "Leave the site in maintenance mode during this check.")
	require(
		sql("SELECT push_enabled FROM `tabCardDAV Account` WHERE name=%s", (args.account,)) == ((0,),),
		"Expected an account with outbound contact sync disabled.",
	)
	total, linked, distinct_bin, distinct_ci = sql(
		"""SELECT (SELECT COUNT(*) FROM `tabContact`), COUNT(*),
		COUNT(DISTINCT carddav_uid COLLATE utf8mb4_bin),
		COUNT(DISTINCT carddav_uid COLLATE utf8mb4_unicode_ci)
		FROM `tabContact` WHERE carddav_account=%s""",
		(args.account,),
	)[0]
	report(
		"Contacts, linked, distinct binary UIDs, distinct case-insensitive UIDs =",
		total,
		linked,
		distinct_bin,
		distinct_ci,
	)
	require((total, linked) == (args.total, args.linked), "Unexpected contact counts.")
	require(distinct_bin == linked, "Check missing or duplicate binary UIDs.")
	index = sql(
		"""SELECT COLUMN_NAME, NON_UNIQUE, SUB_PART FROM information_schema.STATISTICS
		WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='tabContact' AND INDEX_NAME=%s
		ORDER BY SEQ_IN_INDEX""",
		(CONTACT_INDEX,),
	)
	require(
		tuple(index) == (("carddav_account", 0, None), ("carddav_uid", 0, None)),
		"Expected the full account and UID unique index.",
	)
	columns = sql(
		"""SELECT COLUMN_NAME, CHARACTER_MAXIMUM_LENGTH, COLLATION_NAME, IS_NULLABLE
		FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='tabContact'
		AND COLUMN_NAME IN ('carddav_uid','carddav_href','carddav_etag')"""
	)
	fields = dict(
		sql("""SELECT fieldname, length FROM `tabCustom Field` WHERE dt='Contact'
		AND fieldname IN ('carddav_uid','carddav_href','carddav_etag')""")
	)
	require(len(columns) == 3, "Missing Contact identifier columns.")
	for name, width, collation, nullable in columns:
		report(name, "width, collation, Custom Field length =", width, collation, fields.get(name))
		if args.expect is not None:
			require(
				width == fields.get(name) == CONTACT_LENGTHS[name]
				and collation == "utf8mb4_bin"
				and nullable == "YES",
				"Unexpected identifier schema after migration.",
			)

	# Include unlinked contacts and hash raw cards on the server to limit memory.
	digest = hashlib.sha256()
	for row in sql("""SELECT name, carddav_account, carddav_uid, carddav_href, carddav_etag,
		SHA2(carddav_raw, 256), carddav_synced_at, address, archived, exclude_from_address_book
		FROM `tabContact` ORDER BY BINARY name"""):
		digest.update(json.dumps(row, default=str).encode())
	if args.expect is not None:
		require(digest.hexdigest() == args.expect, "Contact data changed during migration.")
		report("PASS. Contact links and sync data match. Schema, index and disabled push verified.")
	else:
		report("Preflight passed. Contact fingerprint follows on stdout.")
		print(digest.hexdigest())


def main():
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument("site")
	parser.add_argument("account")
	parser.add_argument("--total", required=True, type=int)
	parser.add_argument("--linked", required=True, type=int)
	parser.add_argument(
		"--expect", help="Before-migration fingerprint. Supplying this checks the final schema."
	)
	args = parser.parse_args()
	frappe.init(site=args.site)
	try:
		frappe.connect()
		frappe.db.begin(read_only=True)
		try:
			check(args)
		finally:
			frappe.db.rollback()
	finally:
		frappe.destroy()


if __name__ == "__main__":
	main()
