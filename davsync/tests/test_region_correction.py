"""An accepted vCard can contain a region where its country should be."""

import json
from unittest.mock import patch

import frappe

from davsync.carddav import address_review, policy, pull, push, vcard, write_intent
from davsync.tests.helpers import make_contact, tag
from davsync.tests.test_contacts import FakeServer
from davsync.tests.test_multi_address import HOME, WORK
from davsync.tests.test_policy import UK, PolicyCase

OLD = HOME.replace(UK, "Cheshire")
NEW = HOME.replace("Chester;;", "Chester;Cheshire;")


class TestRegionCorrection(PolicyCase):
	def setUp(self):
		super().setUp()
		self.enterContext(patch.object(pull, "default_country", return_value=UK))

	def legacy(self, *others):
		doc = self.start(OLD, *others)
		self.home = next(r.name for r in policy.address_versions(doc.name) if r.carddav_type == "home")
		# Recreate the persisted default from a legacy import, before the Outlook edit.
		frappe.db.set_value("Address", self.home, "country", UK)
		return doc.reload()

	def options(self):
		row = self.row()
		return policy.address_options(row.name, str(row.modified))["items"]

	def test_resolve_existing_conflict_without_replacing_address(self):
		doc = self.legacy()
		before = frappe.get_doc("Address", self.home)
		links = [r.name for r in before.links]
		count = frappe.db.count("Address")
		self.edit(OLD, NEW)
		row = self.row()
		self.assertEqual(row.reason, "Conflict")
		self.assertEqual(set(json.loads(row.changes)["addresses"]), {"frappe", "incoming"})
		[item] = self.options()
		self.assertEqual(item["actions"], ["Keep Frappe", "Correct address"])
		self.assertEqual(item["target"], self.home)
		for action in ("Add address", "Record move", "Remove address", "Accept country label"):
			self.assertRaises(frappe.ValidationError, self.decide, action)
		with patch.object(push, "enqueue_push") as enqueue:
			self.assertEqual(policy.decide(row.name, "Correct address", str(row.modified)), "Resolved")
			enqueue.assert_not_called()
		self.assertEqual(row.reload().decision, "Correct address")
		self.assertEqual(doc.reload().address, self.home)
		self.assertEqual(frappe.db.count("Address"), count)
		saved = frappe.get_doc("Address", self.home)
		self.assertEqual(saved.state, "Cheshire")
		self.assertEqual([r.name for r in saved.links], links)
		for field in (
			"address_line1",
			"address_line2",
			"city",
			"pincode",
			"country",
			"carddav_type",
			"disabled",
		):
			self.assertEqual(saved.get(field), before.get(field))
		self.assertEqual(doc.carddav_etag, FakeServer.cards[self.href][0])
		self.assertEqual(doc.carddav_raw, self.remote(self.href).raw)
		self.assertTrue(doc.carddav_synced_at)
		self.assertEqual(push.push_contact(self.account, doc.name), "unchanged")
		self.assertFalse(self.pull()["failed"])
		self.assertFalse(policy.pending(self.account))
		self.assertFalse(write_intent.has_unresolved(self.account))
		self.assertFalse(FakeServer.calls)

	def test_unrelated_selected_address_and_country_spelling_are_preserved(self):
		doc = self.legacy(WORK)
		work = next(r.name for r in policy.address_versions(doc.name) if r.carddav_type == "work")
		frappe.db.set_value("Contact", doc.name, "address", work)
		self.edit(OLD, NEW.replace(UK, "England"))
		self.assertEqual(self.decide("Correct address"), "Resolved")
		self.assertEqual(doc.reload().address, work)
		self.assertEqual(frappe.db.get_value("Address", self.home, "country"), UK)
		self.assertEqual(frappe.db.get_value("Address", self.home, "state"), "Cheshire")
		self.assertEqual(push.push_contact(self.account, doc.name), "unchanged")
		self.assertFalse(FakeServer.calls)

	def test_refuse_unrelated_or_ambiguous_changes(self):
		doc = self.legacy()
		incoming = vcard.parse(NEW).addresses[0]

		def choices(*addresses):
			return address_review.plan(doc, addresses)[0]["actions"]

		for change in (
			dict(street="31 Test Road"),
			dict(street="30 Test Road\nFlat 1"),
			dict(city="Leeds"),
			dict(postcode="CH1 2AA"),
			dict(region="Other County"),
			dict(country="France"),
			dict(country="Atlantis"),
			dict(type="home,pref"),
		):
			with self.subTest(change=change):
				self.assertEqual(choices({**incoming, **change}), ["Keep Frappe"])
		self.assertEqual(choices(incoming, incoming), ["Keep Frappe"])
		self.assertEqual(choices(incoming, dict(incoming, type="work")), ["Keep Frappe"])
		frappe.db.set_value("Address", self.home, "state", "Local edit")
		self.assertEqual(choices(incoming), ["Keep Frappe"])

	def test_no_second_same_role_target(self):
		doc = self.legacy()
		pull.insert_address(
			"Contact", doc.name, doc.name, pull.address_fields(vcard.parse(WORK).addresses[0]), "home"
		)
		self.edit(OLD, NEW)
		self.assertRaises(frappe.ValidationError, self.decide, "Correct address")
		self.assertFalse(frappe.db.get_value("Address", self.home, "state"))

	def test_shared_link_at_approval_blocks_correction(self):
		self.legacy()
		self.edit(OLD, NEW)
		self.assertIn("Correct address", self.options()[0]["actions"])
		other = make_contact(tag(), address=self.home)
		self.assertRaisesRegex(frappe.ValidationError, "shared", self.decide, "Correct address")
		self.assertEqual(other.reload().address, self.home)
		self.assertFalse(frappe.db.get_value("Address", self.home, "state"))
		self.assertEqual(self.row().status, "Pending")

	def test_shared_dynamic_link_remains_protected(self):
		self.legacy()
		addr = frappe.get_doc("Address", self.home)
		addr.append("links", dict(link_doctype="User", link_name=self.owner))
		addr.save()
		self.edit(OLD, NEW)
		self.assertRaisesRegex(frappe.ValidationError, "shared", self.decide, "Correct address")
		self.assertFalse(addr.reload().state)

	def test_stale_or_changed_proposal_cannot_overwrite_county(self):
		self.legacy()
		self.edit(OLD, NEW)
		self.edit("Cheshire", "Changed", False)
		self.assertRaisesRegex(
			frappe.ValidationError, "Remote contact changed", self.decide, "Correct address"
		)
		self.assertFalse(frappe.db.get_value("Address", self.home, "state"))
		frappe.db.set_value("Address", self.home, "state", "Local edit")
		self.assertEqual(self.decide("Correct address"), "refresh")
		self.assertEqual(frappe.db.get_value("Address", self.home, "state"), "Local edit")
		self.assertEqual(self.row().status, "Pending")

	def test_same_street_in_another_role_does_not_establish_identity(self):
		self.legacy(HOME.replace("TYPE=HOME", "TYPE=WORK"))
		self.edit(OLD, NEW)
		self.assertEqual(self.options()[0]["actions"], ["Keep Frappe"])
		self.assertRaises(frappe.ValidationError, self.decide, "Correct address")

	def test_batch_corrects_only_selected_county(self):
		doc = self.legacy(WORK)
		work = next(r.name for r in policy.address_versions(doc.name) if r.carddav_type == "work")
		self.edit(OLD, NEW, False)
		self.edit("50 Business", "51 Business")
		choices = {
			item["key"]: "Correct address" if item["slot"] == "home" else "Keep Frappe"
			for item in self.options()
		}
		row = self.row()
		self.assertEqual(
			policy.decide(row.name, "Review addresses", str(row.modified), json.dumps(choices)), "Resolved"
		)
		self.assertEqual(frappe.db.get_value("Address", self.home, "state"), "Cheshire")
		self.assertEqual(frappe.db.get_value("Address", work, "address_line1"), "50 Business Road")
		self.assertFalse(FakeServer.calls)

	def test_correction_is_not_a_country_alias(self):
		self.assertIsNone(pull.country_for("Cheshire"))
		original = OLD.replace("Cheshire", "Example Region")
		doc = self.start(original)
		frappe.db.set_value("Address", doc.address, "country", "France")
		self.edit(original, NEW.replace("Cheshire", "Example Region").replace(UK, "France"))
		self.assertEqual(self.decide("Correct address"), "Resolved")
		self.assertEqual(frappe.db.get_value("Address", doc.address, "state"), "Example Region")
		self.assertEqual(frappe.db.get_value("Address", doc.address, "country"), "France")
