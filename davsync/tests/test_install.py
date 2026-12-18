import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, call, patch
from uuid import uuid4

import frappe
from frappe.tests import IntegrationTestCase

from davsync import hooks, install
from davsync.carddav.write_intent import independent_database


class TestIdentifierCollation(TestCase):
	def setUp(self):
		self.db = self.enterContext(patch.object(install.frappe, "db", Mock()))
		self.db.get_values.return_value = []
		self.clear = self.enterContext(patch.object(install.frappe, "clear_cache"))
		self.enterContext(patch.object(install.frappe, "conf", {"db_type": "mariadb"}))

	def column(self, name="carddav_uid", collation="utf8mb4_bin", length=140):
		return frappe._dict(
			COLUMN_NAME=name,
			DATA_TYPE="varchar",
			CHARACTER_MAXIMUM_LENGTH=length,
			IS_NULLABLE="YES",
			COLUMN_DEFAULT="NULL",
			CHARACTER_SET_NAME="utf8mb4",
			COLLATION_NAME=collation,
			EXTRA="",
			COLUMN_COMMENT="",
		)

	def field(self, name, length):
		return frappe._dict(name="Contact-" + name, fieldname=name, fieldtype="Data", length=length)

	def test_hook_precedes_fixtures_and_tracks_fixture_lengths(self):
		self.assertEqual(hooks.before_migrate, "davsync.install.prepare_contact_identifiers")
		path = Path(install.__file__).parent / "fixtures" / "custom_field.json"
		lengths = {
			row["fieldname"]: row["length"]
			for row in json.loads(path.read_text())
			if row.get("dt") == "Contact" and row.get("fieldname") in install.CONTACT_LENGTHS
		}
		self.assertEqual(lengths, install.CONTACT_LENGTHS)

	def test_upgrade_existing_binary_columns(self):
		self.db.sql.return_value = [self.column(name) for name in install.CONTACT_LENGTHS]
		self.db.get_values.return_value = [self.field(name, 0) for name in install.CONTACT_LENGTHS]
		install.prepare_contact_identifiers()
		self.db.sql_ddl.assert_called_once()
		sql = self.db.sql_ddl.call_args.args[0]
		for name, length in install.CONTACT_LENGTHS.items():
			self.assertIn(
				f"MODIFY COLUMN `{name}` varchar({length}) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NULL DEFAULT NULL",
				sql,
			)
		self.assertNotIn("DROP", sql)
		self.assertEqual(self.db.set_value.call_count, 3)
		self.clear.assert_called_once_with(doctype="Contact")

	def test_failed_fixture_and_mixed_physical_states(self):
		self.db.sql.return_value = [
			self.column(),
			self.column("carddav_href", length=512),
			self.column("carddav_etag", collation="utf8mb4_unicode_ci", length=255),
		]
		self.db.get_values.return_value = [self.field("carddav_uid", 255), self.field("carddav_href", 0)]
		install.prepare_contact_identifiers()
		sql = self.db.sql_ddl.call_args.args[0]
		self.assertIn("`carddav_uid` varchar(255)", sql)
		self.assertIn("`carddav_etag` varchar(255)", sql)
		self.assertNotIn("carddav_href", sql)
		self.db.set_value.assert_called_once_with(
			"Custom Field", "Contact-carddav_href", "length", 512, update_modified=False
		)

	def test_interrupted_after_ddl_only_repairs_metadata(self):
		self.db.sql.return_value = [self.column(length=255)]
		self.db.get_values.return_value = [self.field("carddav_uid", 0)]
		install.prepare_contact_identifiers()
		self.db.sql_ddl.assert_not_called()
		self.assertEqual(
			self.db.set_value.call_args,
			call("Custom Field", "Contact-carddav_uid", "length", 255, update_modified=False),
		)

	def test_current_or_missing_columns_are_noop(self):
		for columns in ([], [self.column(length=255)]):
			self.db.sql.return_value = columns
			self.db.get_values.return_value = [self.field("carddav_uid", 255)] if columns else []
			install.prepare_contact_identifiers()
		self.db.sql_ddl.assert_not_called()
		self.db.set_value.assert_not_called()
		self.clear.assert_not_called()

	def test_never_shrink_or_discard_custom_definition(self):
		for change in (
			{"CHARACTER_MAXIMUM_LENGTH": 300},
			{"DATA_TYPE": "text"},
			{"COLUMN_DEFAULT": "'NULL'"},
			{"IS_NULLABLE": "NO"},
			{"COLUMN_COMMENT": "Custom"},
			{"CHARACTER_SET_NAME": "latin1"},
		):
			row = self.column()
			row.update(change)
			self.db.sql.return_value = [self.column("carddav_href"), row]
			self.assertRaises(frappe.ValidationError, install.prepare_contact_identifiers)
		self.db.get_values.return_value = [self.field("carddav_uid", 512)]
		self.assertRaises(frappe.ValidationError, install.prepare_contact_identifiers)
		self.db.sql_ddl.assert_not_called()
		self.db.set_value.assert_not_called()

	def test_skips_postgresql(self):
		install.frappe.conf["db_type"] = "postgres"
		install.prepare_contact_identifiers()
		install.ensure_case_sensitive_identifiers()
		self.db.get_values.assert_not_called()
		self.db.sql.assert_not_called()
		self.db.sql_ddl.assert_not_called()


class TestPopulatedIdentifierUpgrade(IntegrationTestCase):
	def test_mariadb_upgrade_with_case_distinct_identifiers(self):
		"""Run real DDL against an isolated table on a separate connection."""
		if frappe.conf.db_type != "mariadb":
			self.skipTest("MariaDB-specific collation")
		table = "davsync_upgrade_" + uuid4().hex
		with independent_database() as db:
			db.sql_ddl(f"""CREATE TABLE `{table}` (
				id int primary key, carddav_account varchar(140),
				carddav_uid varchar(140) COLLATE utf8mb4_bin,
				carddav_href varchar(140) COLLATE utf8mb4_bin,
				carddav_etag varchar(140) COLLATE utf8mb4_bin,
				carddav_raw longtext, carddav_synced_at datetime(6),
				UNIQUE KEY unique_carddav_account_uid (carddav_account, carddav_uid)
			) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""")
			try:
				self.check_upgrade(db, table)
			finally:
				db.sql_ddl(f"DROP TABLE `{table}`")

	def check_upgrade(self, db, table):
		db.sql(f"""INSERT INTO `{table}` VALUES
			(1,'Provider','AbC','/AbC.vcf','"A"','UID:AbC',NOW(6)),
			(2,'Provider','abc','/abc.vcf','"a"','UID:abc',NOW(6)),
			(3,NULL,NULL,NULL,NULL,NULL,NULL),
			(4,'Other','AbC','/AbC.vcf','"B"','UID:AbC',NULL)""")
		read = f"SELECT * FROM `{table}` ORDER BY id"
		before = db.sql(read)
		# Frappe's unqualified MODIFY inherits the table collation. The key
		# rejects the two distinct provider IDs even with no NULLs in that account.
		with self.assertRaises(Exception) as failure:
			db.sql_ddl(f"ALTER TABLE `{table}` MODIFY `carddav_uid` varchar(255)")
		self.assertEqual(failure.exception.args[0], 1062)
		self.assertEqual(db.sql(read), before)

		# Route the production metadata lookup and ALTER to this probe table only.
		def query(sql, **kwargs):
			self.assertIn("tabContact", sql)
			return db.sql(sql.replace("tabContact", table), **kwargs)

		with patch.object(install, "frappe", frappe._dict(conf=frappe.conf, db=Mock())) as site:
			site.db.sql.side_effect = query
			site.db.sql_ddl.side_effect = query
			install.ensure_case_sensitive_identifiers()
			install.ensure_case_sensitive_identifiers()
			site.db.sql_ddl.assert_called_once()

		self.assertEqual(db.sql(read), before)
		columns = {c.Field: c for c in db.sql(f"SHOW FULL COLUMNS FROM `{table}`", as_dict=True)}
		for name, length in install.CONTACT_LENGTHS.items():
			self.assertEqual(
				(columns[name].Type, columns[name].Collation), (f"varchar({length})", "utf8mb4_bin")
			)
		keys = db.sql(f"SHOW INDEX FROM `{table}` WHERE Key_name='unique_carddav_account_uid'", as_dict=True)
		self.assertEqual(
			[(k.Column_name, k.Non_unique, k.Sub_part) for k in keys],
			[("carddav_account", 0, None), ("carddav_uid", 0, None)],
		)
		with self.assertRaises(Exception) as duplicate:
			db.sql(f"INSERT INTO `{table}` (id,carddav_account,carddav_uid) VALUES (5,'Provider','AbC')")
		self.assertEqual(duplicate.exception.args[0], 1062)
