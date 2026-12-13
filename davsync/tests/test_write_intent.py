from unittest import TestCase
from unittest.mock import Mock, patch

from davsync.carddav import write_intent


class TestWriteIntent(TestCase):
	def test_stable_identifier(self):
		self.assertEqual(
			write_intent.intent_name("contact-1"),
			write_intent.intent_name("contact-1"),
		)
		self.assertNotEqual(
			write_intent.intent_name("contact-1"),
			write_intent.intent_name("contact-2"),
		)

	def test_reservation_committed(self):
		db = Mock()
		conf = Mock(db_type="mariadb")

		with (
			patch.object(
				write_intent, "frappe", Mock(conf=conf)
			),
			patch.object(
				write_intent, "get_db", return_value=db
			),
		):
			name = write_intent.reserve(
				"account", "contact", "uid", "/contact.vcf"
			)

		self.assertEqual(
			name, write_intent.intent_name("contact")
		)
		self.assertEqual(
			[m[0] for m in db.method_calls],
			["sql", "commit", "close"],
		)

	def test_failed_reservation_not_committed(self):
		db = Mock()
		db.sql.side_effect = RuntimeError("duplicate")
		conf = Mock(db_type="mariadb")

		with (
			patch.object(
				write_intent, "frappe", Mock(conf=conf)
			),
			patch.object(
				write_intent, "get_db", return_value=db
			),
		):
			with self.assertRaises(RuntimeError):
				write_intent.reserve(
					"account", "contact", "uid", "/contact.vcf"
				)

		db.commit.assert_not_called()
		db.rollback.assert_called_once()
		db.close.assert_called_once()

	def test_location_is_persisted(self):
		db = Mock()

		with (
			patch.object(
				write_intent, "frappe",
				Mock(conf=Mock(db_type="mariadb"))
			),
			patch.object(
				write_intent, "get_db", return_value=db
			),
		):
			write_intent.record_location("intent", "/actual.EML")

		db.commit.assert_called_once()
		db.close.assert_called_once()

	def test_uncertain_attempt_is_persisted(self):
		db = Mock()

		with (
			patch.object(
				write_intent, "frappe",
				Mock(conf=Mock(db_type="mariadb"))
			),
			patch.object(
				write_intent, "get_db", return_value=db
			),
		):
			write_intent.mark_uncertain(
				"intent", RuntimeError("network failure")
			)

		db.commit.assert_called_once()
		db.close.assert_called_once()

	def test_completion_uses_contact_transaction(self):
		db = Mock()

		with (
			patch.object(
				write_intent, "frappe", Mock(db=db)
			),
			patch.object(write_intent, "get_db") as get_db,
		):
			write_intent.complete("intent")

		db.sql.assert_called_once()
		db.commit.assert_not_called()
		get_db.assert_not_called()
