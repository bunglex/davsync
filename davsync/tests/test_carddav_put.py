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
