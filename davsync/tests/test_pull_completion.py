from unittest import TestCase
from unittest.mock import patch

import frappe

from davsync.carddav.push import pull_completed


class TestPullCompletion(TestCase):
	def completed(self, token=None, last_sync=None, error=""):
		row = frappe._dict(
			sync_token=token,
			last_sync=last_sync,
			last_error=error,
		)
		with patch("davsync.carddav.push.frappe") as mock:
			mock.db.get_value.return_value = row
			return pull_completed("Test Account")

	def test_token_based_provider(self):
		self.assertTrue(self.completed(token="token-123"))

	def test_provider_without_token(self):
		self.assertTrue(
			self.completed(last_sync="2026-12-13 18:08:07")
		)

	def test_never_synchronised(self):
		self.assertFalse(self.completed())

	def test_failed_synchronisation(self):
		self.assertFalse(
			self.completed(
				last_sync="2026-12-13 18:08:07",
				error="Synchronisation failed",
			)
		)

	def test_token_with_error(self):
		self.assertFalse(
			self.completed(token="token-123", error="Failed")
		)

	def test_missing_account(self):
		with patch("davsync.carddav.push.frappe") as mock:
			mock.db.get_value.return_value = None
			self.assertFalse(pull_completed("Missing Account"))
