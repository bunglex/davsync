from unittest.mock import patch

import frappe

from davsync.carddav import policy, push, single, write_intent
from davsync.carddav.client import CardDAVError, PreconditionFailed, TransportError
from davsync.tests.test_contacts import FakeServer
from davsync.tests.test_multi_address import HOME, OTHER, WORK
from davsync.tests.test_policy import PolicyCase

STREET = ("work", "50 Business Road", "55 Business Road")


class TestSinglePush(PolicyCase):
	def setUp(self):
		super().setUp()
		frappe.db.set_value(policy.ACCOUNT, self.account, "push_enabled", 0)
		self.doc = self.start(HOME, WORK, OTHER, "X-KEEP:opaque")
		self.rows = {a.carddav_type: a.name for a in policy.address_versions(self.doc.name)}
		self.edit(OTHER + "\r\n", "")
		self.decide("Remove address")
		frappe.db.set_value("Contact", self.doc.name, "address", self.rows["home"])
		frappe.db.set_value("Address", self.rows["work"], "address_line1", STREET[2])
		self.doc.reload()
		# Retain the runner's outer transaction, including its simulated durable holds.
		self.enterContext(patch.object(frappe.db, "commit"))
		self.enterContext(patch.object(frappe.db, "rollback"))

	def run_one(self, code=None, street=STREET):
		return single.push_one(self.account, self.doc.name, approve=code, street=street)

	def preview(self, street=STREET):
		result = self.run_one(street=street)
		self.assertIn("Preview only. Changed fields: addresses.", result)
		self.assertFalse(FakeServer.calls)
		self.assertFalse(write_intent.has_unresolved(self.account))
		return result.split()[-1]

	def test_address_only_and_no_other_contact(self):
		other_href = self.card("Second", "Contact")
		self.pull()
		other = self.contact_at(other_href)
		frappe.db.set_value("Contact", other.name, "designation", "Pending local edit")
		before_other = FakeServer.cards[other_href]
		original = self.doc.carddav_etag
		before = [frappe.get_doc("Address", name).as_dict() for name in self.rows.values()]
		counts = [frappe.db.count(dt) for dt in ("Contact", "Address")]
		with patch.object(frappe, "enqueue") as enqueue:
			code = self.preview()
			self.assertEqual(push.push_contact(self.account, self.doc.name), "skipped")
			self.assertIn("committed metadata verified", self.run_one(code))
			self.assertRaises(single.Stop, self.run_one, code)
			self.assertIn("Unchanged", self.run_one(street=None))
			enqueue.assert_not_called()
		self.assertEqual(FakeServer.calls, [("put", self.href, original)])
		self.assertEqual(set(FakeServer.cards), {other_href, self.href})
		self.assertEqual(FakeServer.cards[other_href], before_other)
		self.assertEqual(other.reload().carddav_etag, before_other[0])
		self.assertEqual([frappe.db.count(dt) for dt in ("Contact", "Address")], counts)
		self.assertEqual(before, [frappe.get_doc("Address", name).as_dict() for name in self.rows.values()])
		self.assertTrue(frappe.get_doc("Address", self.rows["other"]).has_link("Contact", self.doc.name))
		self.assertEqual(self.doc.reload().address, self.rows["home"])
		remote = self.remote(self.href)
		self.assertCountEqual(
			[(a["type"], a["street"]) for a in remote.addresses],
			[("home", "30 Test Road"), ("work", STREET[2])],
		)
		self.assertNotEqual(self.doc.carddav_etag, original)
		self.assertEqual(self.doc.carddav_etag, FakeServer.cards[self.href][0])
		self.assertEqual(self.doc.carddav_raw, remote.raw)
		self.assertTrue(self.doc.carddav_synced_at)
		self.assertFalse(write_intent.has_unresolved(self.account))
		self.assertFalse(policy.pending(self.account))
		self.assertFalse(frappe.db.get_value(policy.ACCOUNT, self.account, "push_enabled"))

	def test_approval_bound_to_target_and_exact_proposal(self):
		code = self.preview(street=None)
		other = self.card("Another", "Contact")
		self.pull()
		other_name = self.contact_at(other).name
		self.assertRaises(single.Stop, single.push_one, self.account, other_name, approve=code)
		frappe.db.set_value("Contact", other_name, "designation", "Pending edit")
		self.assertRaises(single.Stop, single.push_one, self.account, other_name, approve=code)
		self.assertRaises(single.Stop, self.run_one, code)
		frappe.db.set_value("Contact", self.doc.name, "designation", "Additional edit")
		self.assertRaises(single.Stop, self.run_one, code, None)
		self.assertRaisesRegex(single.Stop, "differs", self.run_one)
		self.assertFalse(FakeServer.calls)

	def test_no_fallback_for_ineligible_contacts(self):
		code = self.preview()
		for field, value in (
			("carddav_account", None),
			("carddav_uid", None),
			("carddav_href", ""),
			("carddav_etag", "*"),
			("carddav_raw", ""),
			("archived", 1),
			("exclude_from_address_book", 1),
		):
			with self.subTest(field=field):
				frappe.db.set_value("Contact", self.doc.name, field, value)
				self.assertRaises(CardDAVError, self.run_one, code)
				frappe.db.set_value("Contact", self.doc.name, field, self.doc.get(field))
		with patch.object(push, "is_visible", return_value=False):
			self.assertRaises(single.Stop, self.run_one, code)
		self.assertFalse(FakeServer.calls)
		self.assertFalse(write_intent.has_unresolved(self.account))

	def test_account_and_selector_restrictions(self):
		for key in ("", None, [self.doc.name], {"name": self.doc.name}):
			self.assertRaises(single.Stop, single.push_one, self.account, key)
		for field, value in (("enabled", 0), ("push_enabled", 1), ("frappe_authoritative", 0)):
			frappe.db.set_value(policy.ACCOUNT, self.account, field, value)
			self.assertRaises(single.Stop, self.run_one)
			frappe.db.set_value(policy.ACCOUNT, self.account, field, 1 - value)
		self.assertRaises(CardDAVError, single.push_one, self.account.lower(), self.doc.name)
		self.assertRaises(CardDAVError, single.push_one, self.account, self.doc.name.lower())
		self.assertFalse(FakeServer.calls)

	def test_pending_review_blocks_before_dav(self):
		code = self.preview()
		self.edit("30 Test Road", "31 Test Road")
		self.assertTrue(policy.pending(self.account))
		with patch.object(push, "CardDAVClient") as client:
			self.assertRaisesRegex(single.Stop, "reviews", self.run_one, code)
			client.assert_not_called()

	def test_changed_or_recycled_remote_blocks_before_reservation(self):
		code = self.preview()
		etag, raw = FakeServer.cards[self.href]
		for current in (
			(FakeServer.new_etag(), raw),
			(etag, raw.replace("opaque", "changed")),
			(etag, raw.replace(self.doc.carddav_uid, "unrelated")),
		):
			FakeServer.cards[self.href] = current
			self.assertRaises(CardDAVError, self.run_one, code)
		self.assertFalse(FakeServer.calls)
		self.assertFalse(write_intent.has_unresolved(self.account))

	def test_missing_gateway_guard(self):
		with patch.object(FakeServer, "davmail", True):
			self.assertRaisesRegex(CardDAVError, "photograph", self.run_one)
		self.assertFalse(FakeServer.calls)
		self.assertFalse(write_intent.has_unresolved(self.account))

	def test_uncertainty_and_412_block_further_attempts(self):
		code = self.preview()
		with patch.object(FakeServer, "put_card", side_effect=PreconditionFailed()) as put:
			self.assertRaises(PreconditionFailed, self.run_one, code)
			self.assertRaisesRegex(CardDAVError, "unresolved", self.run_one, code)
			put.assert_called_once()
		self.assertTrue(write_intent.has_unresolved(self.account))

	def test_lost_response_uses_native_readback(self):
		code = self.preview()

		def lost(href, text, etag):
			self.assertTrue(write_intent.pending_update(self.doc.name))
			FakeServer(self.account).put(href, text, etag)
			raise TransportError()

		with patch.object(FakeServer, "put_card", side_effect=lost):
			self.assertIn("Updated", self.run_one(code))
		self.assertEqual(len(FakeServer.calls), 1)
		self.assertFalse(write_intent.has_unresolved(self.account))

	def test_shared_correction_stops_even_after_preview(self):
		code = self.preview()
		other = self.card("Another", "Resident")
		self.pull()
		address = frappe.get_doc("Address", self.rows["work"])
		address.append("links", dict(link_doctype="Contact", link_name=self.contact_at(other).name))
		address.save()
		self.assertRaises(frappe.ValidationError, self.run_one, code)
		self.assertFalse(FakeServer.calls)

	def test_web_or_non_admin_context_denied(self):
		with patch.object(frappe.local, "request", object(), create=True):
			self.assertRaises(single.Stop, self.run_one)
		with patch.dict(frappe.session, user=self.owner):
			self.assertRaises(single.Stop, self.run_one)
		self.assertFalse(FakeServer.calls)

	def test_alias_rebinding_is_out_of_scope(self):
		code = self.preview()
		etag, raw = FakeServer.cards[self.href]
		with patch.object(FakeServer, "read_update_target", return_value=(self.href + "new", etag, raw)):
			self.assertRaises(single.Stop, self.run_one, code)
		self.assertFalse(FakeServer.calls)

	def test_guarded_davmail_requires_same_capability_on_approval(self):
		with (
			patch.object(FakeServer, "davmail", True),
			patch.object(
				FakeServer,
				"guarded_member",
				(FakeServer(self.account).member(self.href), self.doc.carddav_etag),
			),
		):
			code = self.preview()
		self.assertRaises(single.Stop, self.run_one, code)
		self.assertFalse(FakeServer.calls)

	def test_unresolved_creation_elsewhere_blocks_approval(self):
		code = self.preview()
		write_intent.reserve(self.account, "Synthetic pending", "Synthetic", "/pending.vcf")
		self.assertRaisesRegex(CardDAVError, "unresolved", self.run_one, code)
		self.assertFalse(FakeServer.calls)

	def test_busy_account_lock_is_not_bypassed(self):
		code = self.preview()
		with patch.object(write_intent, "account_lock", side_effect=CardDAVError("busy")) as lock:
			self.assertRaisesRegex(CardDAVError, "busy", self.run_one, code)
			lock.assert_called_once_with(self.account)
		self.assertFalse(FakeServer.calls)
