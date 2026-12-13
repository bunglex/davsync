from unittest import TestCase
from unittest.mock import Mock, patch

from davsync.dav_sync.doctype.carddav_account.carddav_account import (
	CardDAVAccount,
)


class TestAccountConnection(TestCase):
	def setUp(self):
		patcher = patch(
		        "davsync.carddav.write_intent.acquire_account_lock_for_transaction"
		)
		self.acquire_account_lock = patcher.start()
		self.addCleanup(patcher.stop)

	def account(self, changed=()):
		doc = Mock()
		doc.name = "Test Account"
		doc.has_value_changed.side_effect = lambda f: f in changed
		doc.sync_token = "old-token"
		doc.last_sync = "2026-12-13 18:08:07"
		doc.last_error = ""
		doc.last_result = "Successful"
		return doc

	@patch("davsync.dav_sync.doctype.carddav_account.carddav_account.frappe")
	def test_unchanged_connection(self, db):
		doc = self.account()
		CardDAVAccount.validate_contact_connection(doc)
		db.db.exists.assert_not_called()
		self.assertEqual(doc.sync_token, "old-token")

	@patch("davsync.dav_sync.doctype.carddav_account.carddav_account.frappe")
	def test_password_change_allowed(self, db):
		doc = self.account(("app_password",))
		CardDAVAccount.validate_contact_connection(doc)
		db.db.exists.assert_not_called()
		self.assertEqual(doc.sync_token, "old-token")

	@patch("davsync.carddav.write_intent.has_unresolved", return_value=False)
	@patch("davsync.dav_sync.doctype.carddav_account.carddav_account.frappe")
	def test_reset_without_linked_contacts(self, db, has_unresolved):
		db.db.exists.return_value = None
		for field in ("server_url", "username", "address_book_url"):
			with self.subTest(field=field):
				doc = self.account((field,))
				CardDAVAccount.validate_contact_connection(doc)
				self.assertIsNone(doc.sync_token)
				self.assertIsNone(doc.last_sync)
				self.assertIsNone(doc.last_error)
				self.assertIsNone(doc.last_result)

	@patch("davsync.carddav.write_intent.has_unresolved", return_value=False)
	@patch("davsync.dav_sync.doctype.carddav_account.carddav_account._", side_effect=lambda text: text)
	@patch("davsync.dav_sync.doctype.carddav_account.carddav_account.frappe")
	def test_block_change_with_linked_contacts(self, db, throw, has_unresolved):
		db.db.exists.return_value = "Existing Contact"
		db.throw.side_effect = ValueError("Blocked")
		for field in ("server_url", "username", "address_book_url"):
			with self.subTest(field=field):
				doc = self.account((field,))
				with self.assertRaises(ValueError):
					CardDAVAccount.validate_contact_connection(doc)
				self.assertEqual(doc.sync_token, "old-token")

	@patch("davsync.carddav.write_intent.has_unresolved", return_value=True)
	@patch("davsync.dav_sync.doctype.carddav_account.carddav_account._", side_effect=lambda text: text)
	@patch("davsync.dav_sync.doctype.carddav_account.carddav_account.frappe")
	def test_block_change_with_unresolved_creation(self, db, translate, has_unresolved):
		db.throw.side_effect = ValueError("Blocked")
		doc = self.account(("address_book_url",))

		with self.assertRaises(ValueError):
			CardDAVAccount.validate_contact_connection(doc)

		has_unresolved.assert_called_once_with(doc.name)
		db.db.exists.assert_not_called()
