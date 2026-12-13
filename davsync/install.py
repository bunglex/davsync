import frappe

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


def ensure_case_sensitive_identifiers():
	"""Preserve case-sensitive CardDAV identifiers on MariaDB."""
	if frappe.conf.get("db_type", "mariadb") != "mariadb":
		return

	columns = frappe.db.sql(
		"""select COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE,
		COLUMN_DEFAULT, CHARACTER_SET_NAME, COLLATION_NAME
		from information_schema.COLUMNS
		where TABLE_SCHEMA = DATABASE()
		and TABLE_NAME = 'tabContact'
		and COLUMN_NAME in ('carddav_uid', 'carddav_href', 'carddav_etag')""",
		as_dict=True,
	)

	changes = []
	for column in columns:
		if column.COLLATION_NAME == "utf8mb4_bin":
			continue
		if column.CHARACTER_SET_NAME != "utf8mb4":
			continue
		if not column.COLUMN_TYPE.lower().startswith("varchar("):
			continue
		if column.IS_NULLABLE != "YES":
			continue
		if column.COLUMN_DEFAULT not in (None, "NULL"):
			continue

		changes.append(
			f"MODIFY COLUMN `{column.COLUMN_NAME}` "
			f"{column.COLUMN_TYPE} "
			"COLLATE utf8mb4_bin NULL DEFAULT NULL"
		)

	if changes:
		frappe.db.sql_ddl(
			"ALTER TABLE `tabContact` " + ", ".join(changes)
		)
