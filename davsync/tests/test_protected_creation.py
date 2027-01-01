from unittest import TestCase
from unittest.mock import Mock, patch

from davsync.carddav import push, vcard
from davsync.carddav.client import PreconditionFailed, ResourceNotFound

HREF = "/contacts/provisional.vcf"
LOCATION = "/contacts/provisional.EML"
CANONICAL = "/contacts/ActualUID.vcf"

REMOTE = (
	"BEGIN:VCARD\n"
	"VERSION:4.0\n"
	"UID:ActualUID\n"
	"FN:Test Contact\n"
	"END:VCARD\n"
)


class TestProtectedCreation(TestCase):
	def setUp(self):
		exists = patch.object(push.frappe.db, "exists", return_value=False)
		self.exists = exists.start()
		self.addCleanup(exists.stop)
		self.enterContext(patch.object(push.frappe.db, "get_values", return_value=[]))
		self.client = Mock()
		self.client.member_key.side_effect = lambda path: path
		self.doc = Mock(name="contact")
		self.doc.name = "contact-1"
		self.doc.address = None
		self.text = REMOTE.replace("ActualUID", "provisional")
		self.card = vcard.parse(self.text)
		self.client.put_card.return_value = LOCATION, ""
		self.client.read_card.return_value = REMOTE, '"actual"'
		self.client.list_all.return_value = [(CANONICAL, '"actual"')], [], "", True
		self.client.multiget.return_value = [(CANONICAL, '"actual"', REMOTE)]

		for name in ("write_intent", "store", "now_datetime"):
			patcher = patch.object(push, name)
			setattr(self, name, patcher.start())
			self.addCleanup(patcher.stop)

		self.write_intent.pending_update.return_value = None
		self.write_intent.reserve.return_value = "intent"

	def create(self):
		return push.create_card(
			self.client, "account", self.doc,
			HREF, self.card, self.text, inventory={}
		)

	def test_actual_remote_identity_is_stored(self):
		self.assertEqual(self.create(), "created")
		self.client.read_card.assert_called_once_with(LOCATION)
		self.client.multiget.assert_called_once_with([CANONICAL])

		values = self.store.call_args.args[1]

		self.assertEqual(values["carddav_uid"], "ActualUID")
		self.assertEqual(values["carddav_href"], CANONICAL)
		self.assertEqual(values["carddav_etag"], '"actual"')

		self.write_intent.complete.assert_called_once_with(
			"intent"
		)

	def test_duplicate_readback_stays_unresolved(self):
		self.exists.return_value = True
		self.assertRaises(push.CardDAVError, self.create)
		self.write_intent.mark_uncertain.assert_called_once()
		self.store.assert_not_called()

	def test_uid_must_be_inside_the_single_card(self):
		outside = REMOTE.replace("UID:ActualUID\n", "") + "UID:ActualUID\n"
		for alias, listed in ((outside, REMOTE), (REMOTE, outside)):
			self.client.read_card.return_value = alias, '"actual"'
			self.client.multiget.return_value = [(CANONICAL, '"actual"', listed)]
			with self.subTest(alias=alias), self.assertRaises(push.CardDAVError):
				self.create()
		self.store.assert_not_called()
		self.write_intent.complete.assert_not_called()
		self.assertEqual(self.write_intent.mark_uncertain.call_count, 2)

	def test_failed_reservation_prevents_put(self):
		self.write_intent.reserve.side_effect = (
			RuntimeError("reservation exists")
		)

		with self.assertRaises(RuntimeError):
			self.create()

		self.client.put_card.assert_not_called()
		self.store.assert_not_called()

	def test_connection_failure_retains_reservation(self):
		self.client.put_card.side_effect = (
			RuntimeError("connection interrupted")
		)

		with self.assertRaises(RuntimeError):
			self.create()

		self.write_intent.mark_uncertain.assert_called_once()
		self.write_intent.complete.assert_not_called()
		self.store.assert_not_called()

	def test_creation_404_keeps_reservation_and_never_replays(self):
		self.client.put_card.side_effect = ResourceNotFound()
		self.assertRaises(ResourceNotFound, self.create)
		self.client.put_card.assert_called_once_with(HREF, self.text, None)
		self.client.reconcile_card.assert_not_called()
		self.client.read_card.assert_not_called()
		self.write_intent.mark_uncertain.assert_called_once()
		self.write_intent.complete.assert_not_called()
		self.store.assert_not_called()

	def test_failed_reconciliation_retains_reservation(self):
		self.client.multiget.side_effect = (
			RuntimeError("identity unresolved")
		)

		with self.assertRaises(RuntimeError):
			self.create()

		self.write_intent.record_location.assert_called_once()
		self.write_intent.mark_uncertain.assert_called_once()
		self.write_intent.complete.assert_not_called()

	def test_creation_conflict_does_not_overwrite(self):
		self.client.put_card.side_effect = (
			PreconditionFailed("resource exists")
		)

		with self.assertRaises(PreconditionFailed):
			self.create()

		self.client.put_card.assert_called_once()
		self.client.reconcile_card.assert_not_called()
		self.client.read_card.assert_not_called()
		self.store.assert_not_called()

	def test_failed_local_store_does_not_complete(self):
		self.store.side_effect = RuntimeError("database error")

		with self.assertRaises(RuntimeError):
			self.create()

		self.write_intent.complete.assert_not_called()

	def test_unapproved_creation_is_blocked(self):
		from davsync.carddav.client import CardDAVError

		self.doc.carddav_href = None
		with patch.object(push, "card_from_contact", return_value=self.card), self.assertRaises(CardDAVError):
			push.write_card(self.client, "account", self.doc, "https://example.test/contacts/")
		self.write_intent.reserve.assert_not_called()
		self.client.put_card.assert_not_called()

	def test_missing_etag_blocks_creation(self):
		from davsync.carddav.client import CardDAVError

		self.doc.carddav_href = HREF
		self.doc.carddav_etag = None
		self.doc.carddav_raw = None

		with (
			patch.object(
				push, "card_from_contact",
				return_value=self.card
			),
			patch.object(push, "create_card") as create,
		):
			with self.assertRaises(CardDAVError):
				push.write_card(
					self.client,
					"account",
					self.doc,
					"https://example.test/contacts/",
				)

		create.assert_not_called()
		self.client.put.assert_not_called()
