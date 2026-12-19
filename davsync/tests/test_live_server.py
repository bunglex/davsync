import json
import os
import unittest
from contextlib import nullcontext
from unittest.mock import patch

import frappe
import requests
from frappe.tests import IntegrationTestCase

from davsync.caldav import sync
from davsync.carddav import pull, push
from davsync.carddav.client import CardDAVClient
from davsync.tests.helpers import make_carddav_account, make_user, tag
from davsync.tests.ical_fixtures import vevent

SERVER = os.environ.get("DAVSYNC_TEST_SERVER", "")
USER, PASSWORD = os.environ.get("DAVSYNC_TEST_USER", "test"), os.environ.get("DAVSYNC_TEST_PASSWORD", "test")
MKCOL = (
	'<?xml version="1.0"?><d:mkcol xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav">'
	"<d:set><d:prop><d:resourcetype><d:collection/><card:addressbook/></d:resourcetype>"
	"<d:displayname>{name}</d:displayname></d:prop></d:set></d:mkcol>"
)


@unittest.skipUnless(SERVER, "set DAVSYNC_TEST_SERVER to a CardDAV/CalDAV server, e.g. Radicale")
class TestLiveServer(IntegrationTestCase):
	"""Runs against a real server; the CI starts Radicale for it."""

	def setUp(self):
		self.base = SERVER.rstrip("/")
		self.http = requests.Session()
		self.http.auth = (USER, PASSWORD)
		self.book = f"{self.base}/{USER}/contacts-{tag()}/"
		self.calendar = f"{self.base}/{USER}/calendar-{tag()}/"
		self.http.request("MKCOL", self.book, data=MKCOL.format(name="Contacts")).raise_for_status()
		self.http.request("MKCALENDAR", self.calendar).raise_for_status()
		self.owner = make_user("davsync-live@example.test", roles=("System Manager",))
		self.account = make_carddav_account(
			server_url=f"{self.base}/",
			username=USER,
			app_password=PASSWORD,
			address_book_url=self.book,
			calendar_url=self.calendar,
			calendar_since="2026-01-01",
			calendar_enabled=1,
			owner_user=self.owner,
			enabled=1,
			push_enabled=1,
		).name
		for patcher in (
			patch.object(frappe.db, "commit"),
			patch.object(
				push.write_intent, "independent_database", side_effect=lambda: nullcontext(frappe.db)
			),
			patch.object(sync, "today", lambda: "2026-07-01"),
		):
			patcher.start()
			self.addCleanup(patcher.stop)

	def put_card(self, uid, given, family):
		text = f"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uid}\r\nN:{family};{given};;;\r\nFN:{given} {family}\r\nEND:VCARD\r\n"
		self.http.put(
			f"{self.book}{uid}.vcf", data=text, headers={"Content-Type": "text/vcard"}
		).raise_for_status()

	def test_discovery(self):
		client = CardDAVClient(self.account)
		self.assertTrue(client.discover_address_book().startswith(f"{self.base}/{USER}/"))

	def test_two_way_contact_sync(self):
		uid = f"live-{tag()}"
		self.put_card(uid, "Live", "Server")
		self.assertEqual(pull.pull(self.account)["created"], 1)
		self.assertEqual(pull.pull(self.account)["created"], 0)
		name = frappe.db.get_value("Contact", {"carddav_account": self.account, "carddav_uid": uid})
		doc = frappe.get_doc("Contact", name)
		doc.designation = "Tester"
		doc.save()
		self.assertEqual(push.push_contact(self.account, name), "updated")
		text = self.http.get(f"{self.book}{uid}.vcf").text
		self.assertIn("TITLE:Tester", text)
		self.assertEqual(pull.pull(self.account)["updated"], 0)

	def test_calendar_import(self):
		uid = f"live-event-{tag()}"
		body = (
			"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//davsync//test//EN\r\n"
			+ "\r\n".join(
				vevent(
					uid,
					start="20260715T080000Z",
					end="20260715T090000Z",
					tzid="",
					attendees=[("guest@example.test", "Guest")],
				)
			)
			+ "\r\nEND:VCALENDAR\r\n"
		)
		self.http.put(
			f"{self.calendar}{uid}.ics", data=body, headers={"Content-Type": "text/calendar"}
		).raise_for_status()
		self.assertEqual(sync.pull(self.account)["created"], 1)
		self.assertTrue(frappe.db.exists("Event", {"caldav_account": self.account, "caldav_uid": uid}))
		self.http.delete(f"{self.calendar}{uid}.ics").raise_for_status()
		self.assertEqual(sync.pull(self.account)["cancelled"], 1)

	def test_authoritative_move(self):
		self.check_move(shared=False)

	def test_shared_move(self):
		self.check_move(shared=True)

	def check_move(self, shared):
		from davsync.carddav import policy

		frappe.db.set_value(policy.ACCOUNT, self.account, "frappe_authoritative", 1)
		uid = f"move-{tag()}"
		url = f"{self.book}{uid}.vcf"
		text = (
			f"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uid}\r\nN:Move;Live;;;\r\nFN:Live Move\r\n"
			"ADR;TYPE=HOME:;;99 Example Road;Leeds;;LS1 1AA;United Kingdom\r\nEND:VCARD\r\n"
		)
		for number in ("99", "100"):
			self.http.put(
				url,
				data=text.replace("99 Example", f"{number} Example"),
				headers={"Content-Type": "text/vcard"},
			).raise_for_status()
			self.assertFalse(pull.pull(self.account)["failed"])
			doc = frappe.get_doc("Contact", dict(carddav_account=self.account, carddav_uid=uid))
			self.assertEqual(frappe.db.get_value("Address", doc.address, "address_line1"), "99 Example Road")
		old = doc.address
		if shared:
			# A new dependency can appear between pull and approval.
			from davsync.tests.helpers import make_contact

			other = make_contact(tag(), address=old)
		self.assertEqual(push.push_contact(self.account, doc.name), "review")
		row = frappe.get_doc(policy.REVIEW, policy.pending(self.account))
		self.assertEqual(policy.decide(row.name, "Record move", str(row.modified)), "Resolved")
		self.assertEqual(bool(frappe.db.get_value("Address", old, "disabled")), not shared)
		if shared:
			self.assertEqual(other.reload().address, old)
			self.assertEqual(frappe.db.get_value("Address", old, "address_line1"), "99 Example Road")
			self.assertEqual(policy.active_addresses(doc.name), [doc.reload().address])
			self.assertEqual(push.push_contact(self.account, doc.name), "unchanged")
			self.assertNotIn("99 Example Road", self.http.get(url).text)
		self.assertEqual(
			frappe.db.get_value("Address", doc.reload().address, "address_line1"), "100 Example Road"
		)
		self.assertFalse(pull.pull(self.account)["failed"])
		self.assertFalse(policy.pending(self.account))

	def test_multiple_address_review_without_remote_writes(self):
		from davsync.carddav import policy
		from davsync.tests.test_contacts import vcf
		from davsync.tests.test_multi_address import HOME, OTHER, WORK

		frappe.db.set_value(policy.ACCOUNT, self.account, dict(frappe_authoritative=1, push_enabled=0))
		uid = f"multiple-{tag()}"
		url = f"{self.book}{uid}.vcf"

		def receive(*fields):
			self.http.put(
				url,
				data=vcf(uid, "Multiple", "Demo", *fields),
				headers={"Content-Type": "text/vcard"},
			).raise_for_status()
			self.assertFalse(pull.pull(self.account)["failed"])

		receive(HOME)
		doc = frappe.get_doc("Contact", dict(carddav_account=self.account, carddav_uid=uid))
		home = doc.address
		receive(WORK, HOME)
		row = frappe.get_doc(policy.REVIEW, policy.pending(self.account))
		self.assertEqual(policy.decide(row.name, "Add address", str(row.modified)), "Resolved")
		self.assertEqual(doc.reload().address, home)
		receive(OTHER, HOME.replace("30 Test", "32 Test"))
		before = self.http.get(url).content
		row = frappe.get_doc(policy.REVIEW, policy.pending(self.account))
		items = policy.address_options(row.name, str(row.modified))["items"]
		actions = {"home": "Record move", "work": "Remove address", "other": "Add address"}
		choices = {item["key"]: actions[item["slot"]] for item in items}
		self.assertEqual(len(choices), 3)
		self.assertEqual(
			policy.decide(row.name, "Review addresses", str(row.modified), json.dumps(choices)), "Resolved"
		)
		self.assertNotEqual(doc.reload().address, home)
		self.assertEqual(
			{a["street"] for a in push.card_from_contact(doc).addresses}, {"32 Test Road", "70 Other Road"}
		)
		self.assertFalse(pull.pull(self.account)["failed"])
		self.assertFalse(policy.pending(self.account))
		self.assertEqual(self.http.get(url).content, before)
		self.assertFalse(frappe.db.get_value(policy.ACCOUNT, self.account, "push_enabled"))

	def test_renamed_card_with_pending_change(self):
		from davsync.carddav import policy

		frappe.db.set_value(policy.ACCOUNT, self.account, "frappe_authoritative", 1)
		uid = f"rename-{tag()}"
		self.put_card(uid, "Before", "Rename")
		self.assertEqual(pull.pull(self.account)["created"], 1)
		doc = frappe.get_doc("Contact", dict(carddav_account=self.account, carddav_uid=uid))
		old = f"{self.book}{uid}.vcf"
		new = f"{self.book}moved-{uid}.vcf"
		data = self.http.get(old).text.replace("Before", "After")
		self.http.delete(old).raise_for_status()
		self.http.put(new, data=data, headers={"Content-Type": "text/vcard"}).raise_for_status()
		self.assertFalse(pull.pull(self.account)["failed"])
		self.assertEqual(doc.reload().first_name, "Before")
		row = frappe.get_doc(policy.REVIEW, policy.pending(self.account))
		self.assertTrue(row.resource.endswith(f"moved-{uid}.vcf"))
		self.assertEqual(policy.decide(row.name, "Accept", str(row.modified)), "Resolved")
		self.assertEqual(doc.reload().first_name, "After")
		self.assertEqual(doc.carddav_href, row.resource)
		self.assertFalse(pull.pull(self.account)["failed"])
		self.assertFalse(policy.pending(self.account))

	def test_business_update_404_after_save(self):
		self.check_business_update(saved=True)

	def test_business_update_404_before_save(self):
		self.check_business_update(saved=False)

	def check_business_update(self, *, saved):
		"""Radicale persists the card only in the late-error case. Use the real HTTP client."""
		from davsync.carddav import policy, vcard, write_intent
		from davsync.carddav.client import CardDAVError
		from davsync.tests.test_contacts import vcf
		from davsync.tests.test_multi_address import HOME, OTHER, WORK

		frappe.db.set_value(policy.ACCOUNT, self.account, dict(frappe_authoritative=1, push_enabled=0))
		settings = frappe.db.get_value(
			policy.ACCOUNT, self.account, ["owner_user", "address_book_url"], as_dict=True
		)
		uid = "AAkALg" + tag() * 15 + "=="
		url = f"{self.book}{uid}.vcf"
		for fields in ((HOME, WORK, OTHER), (HOME, WORK)):
			self.http.put(
				url, data=vcf(uid, "Address", "Test", *fields), headers={"Content-Type": "text/vcard"}
			).raise_for_status()
			self.assertFalse(pull.pull(self.account)["failed"])
		row = frappe.get_doc(policy.REVIEW, policy.pending(self.account))
		self.assertEqual(policy.decide(row.name, "Remove address", str(row.modified)), "Resolved")
		doc = frappe.get_doc("Contact", dict(carddav_account=self.account, carddav_uid=uid))
		original = doc.carddav_etag
		listed_url = self.base + doc.carddav_href
		self.assertEqual(listed_url, url.replace("=", "%3D"))
		work = next(a.name for a in policy.address_versions(doc.name) if a.carddav_type == "work")
		frappe.db.set_value("Address", work, "address_line1", "55 Business Road")
		client = CardDAVClient(self.account)
		request = client.session.request
		writes = []

		def gateway(method, target, **kwargs):
			if method != "PUT":
				self.assertIn(method, ("GET", "PROPFIND", "REPORT"))
				return request(method, target, **kwargs)
			writes.append(target)
			self.assertEqual(target, listed_url)
			self.assertEqual(kwargs["headers"]["If-Match"], original)
			self.assertNotIn("If-None-Match", kwargs["headers"])
			self.assertEqual(
				{a["type"]: a["street"] for a in vcard.parse(kwargs["data"].decode()).addresses},
				{"home": "30 Test Road", "work": "55 Business Road"},
			)
			if saved:
				response = request(method, target, **kwargs)
				response.raise_for_status()
			else:
				response = requests.Response()
				response._content = b""
				response._content_consumed = True
			response.status_code = 404
			return response

		with (
			patch.object(client.session, "request", side_effect=gateway),
			patch.object(write_intent, "reserve", side_effect=AssertionError("Unexpected creation")),
		):
			self.assertEqual(push.push_contact(self.account, doc.name), "skipped")
			if saved:
				self.assertEqual(push.push_contact(self.account, doc.name, settings, client), "updated")
				self.assertEqual(push.push_contact(self.account, doc.name, settings, client), "unchanged")
			else:
				with self.assertRaisesRegex(CardDAVError, "404.*unchanged"):
					push.push_contact(self.account, doc.name, settings, client)
			self.assertEqual(writes, [listed_url])
		response = self.http.get(url)
		self.assertIn("55 Business Road" if saved else "50 Business Road", response.text)
		self.assertEqual(doc.reload().carddav_etag, response.headers["ETag"])
		self.assertEqual(doc.carddav_etag == original, not saved)
		self.assertEqual(len(client.list_all()[0]), 1)
		self.assertFalse(frappe.db.get_value(policy.ACCOUNT, self.account, "push_enabled"))
		self.assertFalse(policy.pending(self.account))
