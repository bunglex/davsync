from unittest import TestCase
from unittest.mock import Mock

from davsync.carddav.client import (
	CardDAVClient,
	PreconditionFailed,
	UnsafeURL,
)

BOOK = "https://cloud.example.test/contacts/"
HREF = "/contacts/test.vcf"


class TestCardDAVPut(TestCase):
	def client(self, status=201, headers=None):
		client = CardDAVClient.__new__(CardDAVClient)
		client.address_book_url = BOOK
		client.request = Mock(
			return_value=Mock(
				status_code=status,
				headers=headers or {},
			)
		)
		return client

	def test_server_location(self):
		client = self.client(headers={
			"Location": "/contacts/test.EML",
			"ETag": '"new"',
		})
		self.assertEqual(
			client.put_card(HREF, "test", None),
			(BOOK + "test.EML", '"new"'),
		)

	def test_relative_location(self):
		client = self.client(headers={
			"Location": "test.EML",
		})
		self.assertEqual(
			client.put_card(HREF, "test", None),
			(BOOK + "test.EML", ""),
		)

	def test_missing_location(self):
		client = self.client(headers={"ETag": '"new"'})
		self.assertEqual(
			client.put_card(HREF, "test", None),
			(BOOK + "test.vcf", '"new"'),
		)

	def test_create_is_conditional(self):
		client = self.client()
		client.put_card(HREF, "test", None)
		headers = client.request.call_args.kwargs["headers"]
		self.assertEqual(headers["If-None-Match"], "*")
		self.assertNotIn("If-Match", headers)

	def test_update_is_conditional(self):
		client = self.client(status=204)
		client.put_card(HREF, "test", '"old"')
		headers = client.request.call_args.kwargs["headers"]
		self.assertEqual(headers["If-Match"], '"old"')
		self.assertNotIn("If-None-Match", headers)

	def test_precondition_failed(self):
		client = self.client(status=412)
		with self.assertRaises(PreconditionFailed):
			client.put_card(HREF, "test", None)

	def test_external_location_rejected(self):
		client = self.client(headers={
			"Location": "https://evil.example.test/test.vcf",
		})
		with self.assertRaises(UnsafeURL):
			client.put_card(HREF, "test", None)

	def test_other_address_book_rejected(self):
		client = self.client(headers={
			"Location": "/other-book/test.vcf",
		})
		with self.assertRaises(UnsafeURL):
			client.put_card(HREF, "test", None)

	def test_read_card_returns_data_and_etag(self):
		client = self.client(status=200)
		client.request.return_value.content = b"BEGIN:VCARD\nEND:VCARD\n"
		client.request.return_value.headers = {"ETag": '"actual"'}
		text, etag = client.read_card(HREF)
		self.assertEqual(text, "BEGIN:VCARD\nEND:VCARD\n")
		self.assertEqual(etag, '"actual"')
		self.assertEqual(
			client.request.call_args.args,
			("GET", BOOK + "test.vcf"),
		)

	def test_read_card_rejects_external_url(self):
		client = self.client()
		with self.assertRaises(UnsafeURL):
			client.read_card("https://evil.example.test/test.vcf")
		client.request.assert_not_called()

	def test_read_card_rejects_other_address_book(self):
		client = self.client()
		with self.assertRaises(UnsafeURL):
			client.read_card("/other-book/test.vcf")
		client.request.assert_not_called()

	def test_read_card_requires_etag(self):
		from davsync.carddav.client import CardDAVError

		client = self.client(status=200)
		client.request.return_value.content = b"BEGIN:VCARD\nEND:VCARD\n"
		with self.assertRaises(CardDAVError):
			client.read_card(HREF)
		client.request.assert_called_once()

	def test_reconcile_unchanged_location(self):
		client = self.client()
		text = "BEGIN:VCARD\nUID:actual-uid\nEND:VCARD\n"
		client.read_card = Mock(return_value=(text, '"e1"'))
		client.list_all = Mock(
			return_value=([(HREF, '"e1"')], [], "", True)
		)
		client.multiget = Mock()

		self.assertEqual(
			client.reconcile_card(HREF),
			(HREF, '"e1"', text),
		)
		client.multiget.assert_not_called()

	def test_reconcile_server_assigned_location(self):
		client = self.client()
		text = "BEGIN:VCARD\nUID:AbCd123\nEND:VCARD\n"
		canonical = "/contacts/AbCd123.vcf"

		client.read_card = Mock(return_value=(text, '"e1"'))
		client.list_all = Mock(
			return_value=([(canonical, '"e1"')], [], "", True)
		)
		client.multiget = Mock(
			return_value=[(canonical, '"e1"', text)]
		)

		self.assertEqual(
			client.reconcile_card("/contacts/test.EML"),
			(canonical, '"e1"', text),
		)

	def test_reconcile_rejects_different_uid(self):
		from davsync.carddav.client import CardDAVError

		client = self.client()
		text = "BEGIN:VCARD\nUID:AbCd123\nEND:VCARD\n"
		other = "BEGIN:VCARD\nUID:abcd123\nEND:VCARD\n"

		client.read_card = Mock(return_value=(text, '"e1"'))
		client.list_all = Mock(
			return_value=([("/contacts/other.vcf", '"e1"')], [], "", True)
		)
		client.multiget = Mock(
			return_value=[("/contacts/other.vcf", '"e1"', other)]
		)

		with self.assertRaises(CardDAVError):
			client.reconcile_card(HREF)

	def test_reconcile_requires_uid(self):
		from davsync.carddav.client import CardDAVError

		client = self.client()
		client.read_card = Mock(
			return_value=("BEGIN:VCARD\nEND:VCARD\n", '"e1"')
		)

		with self.assertRaises(CardDAVError):
			client.reconcile_card(HREF)

	def test_put_card_disables_automatic_retry(self):
		client = self.client()
		client.put_card(HREF, "test", None)
		self.assertFalse(
			client.request.call_args.kwargs["retry"]
		)

	def test_request_without_retry_stops_after_503(self):
		from davsync.carddav.client import CardDAVError

		client = CardDAVClient.__new__(CardDAVClient)
		client.server_url = "https://cloud.example.test"
		client.address_book_url = BOOK
		client.send = Mock(
			return_value=(Mock(status_code=503), None)
		)

		with self.assertRaises(CardDAVError):
			client.request(
				"PUT", BOOK + "test.vcf", retry=False
			)

		client.send.assert_called_once()

	def test_davmail_without_capability_blocks_even_if_no_photo_visible(self):
		from davsync.carddav.client import CardDAVError

		client = CardDAVClient.__new__(CardDAVClient)
		client.server_url = client.address_book_url = BOOK
		client.send = Mock(
			return_value=(
				Mock(
					status_code=200,
					headers={"ETag": '"v1"', "Server": "DavMail Gateway 7.1.0"},
					content=b"BEGIN:VCARD\nEND:VCARD",
				),
				None,
			)
		)
		client.read_card(HREF)
		self.assertRaises(CardDAVError, client.put_card, HREF, "edit", '"v1"')
		client.send.assert_called_once()

	def test_guard_only_valid_for_current_member_and_version(self):
		from davsync.carddav.client import DAVMAIL_GUARD, DAVMAIL_VERSION, CardDAVError

		client = self.client(200, {"ETag": '"v1"', DAVMAIL_GUARD: DAVMAIL_VERSION})
		client.request.return_value.content = b"PHOTO;VALUE=uri:example"
		client.read_card(HREF)
		for href, version in ((HREF, '"v2"'), ("/contacts/other.vcf", '"v1"')):
			self.assertRaises(CardDAVError, client.put_card, href, "edit", version)
		client.put_card(HREF, "edit", '"v1"')
		headers = client.request.call_args.kwargs["headers"]
		self.assertEqual(headers[DAVMAIL_GUARD], DAVMAIL_VERSION)
		self.assertEqual(headers["If-Match"], '"v1"')
		self.assertRaises(CardDAVError, client.put_card, HREF, "edit", '"v1"')
		self.assertEqual(client.request.call_count, 2)
