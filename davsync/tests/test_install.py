from unittest import TestCase
from unittest.mock import patch

import frappe

from davsync.install import ensure_case_sensitive_identifiers


class TestIdentifierCollation(TestCase):
	def column(self, name="carddav_uid", collation="utf8mb4_unicode_ci", length=140):
		return frappe._dict(
			COLUMN_NAME=name,
			COLUMN_TYPE=f"varchar({length})",
			IS_NULLABLE="YES",
			COLUMN_DEFAULT=None,
			CHARACTER_SET_NAME="utf8mb4",
			COLLATION_NAME=collation,
		)

	@patch("davsync.install.frappe")
	def test_corrects_collation(self, mock):
		mock.conf.get.return_value = "mariadb"
		mock.db.sql.return_value = [
			self.column(),
			self.column("carddav_href"),
			self.column("carddav_etag"),
		]

		ensure_case_sensitive_identifiers()

		mock.db.sql_ddl.assert_called_once()
		sql = mock.db.sql_ddl.call_args.args[0]

		for name in ("carddav_uid", "carddav_href", "carddav_etag"):
			self.assertIn(
				f"MODIFY COLUMN `{name}` varchar(140) "
				"COLLATE utf8mb4_bin NULL DEFAULT NULL",
				sql,
			)

	@patch("davsync.install.frappe")
	def test_already_corrected(self, mock):
		mock.conf.get.return_value = "mariadb"
		mock.db.sql.return_value = [
			self.column(collation="utf8mb4_bin")
		]

		ensure_case_sensitive_identifiers()

		mock.db.sql_ddl.assert_not_called()

	@patch("davsync.install.frappe")
	def test_preserves_length(self, mock):
		mock.conf.get.return_value = "mariadb"
		mock.db.sql.return_value = [
			self.column(length=255)
		]

		ensure_case_sensitive_identifiers()

		self.assertIn(
			"varchar(255)",
			mock.db.sql_ddl.call_args.args[0],
		)

	@patch("davsync.install.frappe")
	def test_missing_columns(self, mock):
		mock.conf.get.return_value = "mariadb"
		mock.db.sql.return_value = []

		ensure_case_sensitive_identifiers()

		mock.db.sql_ddl.assert_not_called()

	@patch("davsync.install.frappe")
	def test_skips_postgresql(self, mock):
		mock.conf.get.return_value = "postgres"

		ensure_case_sensitive_identifiers()

		mock.db.sql.assert_not_called()
		mock.db.sql_ddl.assert_not_called()
