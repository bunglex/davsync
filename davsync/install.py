import frappe

CONTACT_LENGTHS = {"carddav_uid": 255, "carddav_href": 512, "carddav_etag": 255}
CONTACT_INDEX = "unique_carddav_account_uid"
EVENT_INDEX = "unique_caldav_account_uid"
OLD_EVENT_INDEX = "caldav_uid"


def ensure_indexes():
	ensure_case_sensitive_identifiers()
	ensure_unique("Contact", ("carddav_account", "carddav_uid"), CONTACT_INDEX)
	ensure_unique("Event", ("caldav_account", "caldav_uid"), EVENT_INDEX)
	if frappe.db.has_index("tabEvent", OLD_EVENT_INDEX):
		frappe.db.sql_ddl(f"alter table `tabEvent` drop index `{OLD_EVENT_INDEX}`")


def ensure_unique(doctype, fields, name):
	if set(fields) <= set(frappe.db.get_table_columns(doctype)):
		frappe.db.add_unique(doctype, list(fields), name)


def prepare_contact_identifiers():
	"""Run before schema sync and the first Custom Field fixture, including on retries."""
	if frappe.conf.get("db_type", "mariadb") != "mariadb":
		return

	fields = frappe.db.get_values(
		"Custom Field",
		{"dt": "Contact", "fieldname": ["in", list(CONTACT_LENGTHS)]},
		["name", "fieldname", "fieldtype", "length"],
		as_dict=True,
	)
	for field in fields:
		if field.fieldtype != "Data" or (field.length or 0) > CONTACT_LENGTHS[field.fieldname]:
			raise frappe.ValidationError(f"Unexpected Contact Custom Field definition for {field.fieldname}")

	# MariaDB DDL commits independently. Inspect the actual columns on every run,
	# even when a failed fixture already committed the new Custom Field length.
	ensure_case_sensitive_identifiers()

	# Each fixture can trigger updatedb for the *whole* Contact table. Keep all
	# three definitions in step without invoking Custom Field.on_update.
	changed = False
	for field in fields:
		length = CONTACT_LENGTHS[field.fieldname]
		if field.length != length:
			frappe.db.set_value("Custom Field", field.name, "length", length, update_modified=False)
			changed = True
	if changed:
		frappe.clear_cache(doctype="Contact")


def ensure_case_sensitive_identifiers():
	"""Widen in place with the existing composite unique index continuously enforced."""
	if frappe.conf.get("db_type", "mariadb") != "mariadb":
		return

	columns = frappe.db.sql(
		"""select COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, IS_NULLABLE,
		COLUMN_DEFAULT, CHARACTER_SET_NAME, COLLATION_NAME, EXTRA, COLUMN_COMMENT
		from information_schema.COLUMNS
		where TABLE_SCHEMA = DATABASE()
		and TABLE_NAME = 'tabContact'
		and COLUMN_NAME in ('carddav_uid', 'carddav_href', 'carddav_etag')""",
		as_dict=True,
	)

	changes = []
	for column in columns:
		name = column.COLUMN_NAME
		length = CONTACT_LENGTHS[name]
		if (
			column.DATA_TYPE != "varchar"
			or column.CHARACTER_SET_NAME != "utf8mb4"
			or column.IS_NULLABLE != "YES"
			or column.COLUMN_DEFAULT not in (None, "NULL")
			or column.CHARACTER_MAXIMUM_LENGTH > length
			or column.EXTRA
		):
			raise frappe.ValidationError(
				f"Unexpected tabContact.{name} definition. Check the schema before migrating."
			)
		if column.CHARACTER_MAXIMUM_LENGTH == length and column.COLLATION_NAME == "utf8mb4_bin":
			continue
		if column.COLUMN_COMMENT:
			raise frappe.ValidationError(
				f"Check the custom column comment on tabContact.{name} before migrating."
			)
		changes.append(
			f"MODIFY COLUMN `{name}` varchar({length}) "
			"CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NULL DEFAULT NULL"
		)

	if changes:
		frappe.db.sql_ddl("ALTER TABLE `tabContact` " + ", ".join(changes))
