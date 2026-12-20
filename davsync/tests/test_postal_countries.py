"""UK postal labels carry information beyond the Frappe Country link."""

import json
import runpy
from pathlib import Path
from unittest.mock import patch

import frappe

from davsync.carddav import policy, pull, push, single, write_intent
from davsync.carddav.client import CardDAVError
from davsync.tests.test_contacts import FakeServer
from davsync.tests.test_multi_address import HOME, OTHER, WORK
from davsync.tests.test_policy import UK, PolicyCase

ENGLISH = HOME.replace(UK, "England")
WELSH = "ADR;TYPE=HOME:;;10 Example Road;Cardiff;;CF10 1AA;Wales"


class TestPostalCountries(PolicyCase):
	def setUp(self):
		super().setUp()
		self.enterContext(patch.object(pull, "default_country", return_value=UK))

	def options(self):
		row = self.row()
		return policy.address_options(row.name, str(row.modified))["items"]

	def blocked(self, doc):
		with self.assertRaisesRegex(CardDAVError, "country"):
			push.push_contact(self.account, doc.name)
		self.assertFalse(FakeServer.calls)
		self.assertFalse(write_intent.has_unresolved(self.account))

	def test_explicit_nations_do_not_depend_on_default(self):
		with patch.object(pull, "default_country", return_value="France"):
			for value in ("England", " Wales ", "SCOTLAND", "northern ireland"):
				self.assertEqual(pull.country_for(value), UK)
			self.assertEqual(pull.country_for(""), "France")
			self.assertEqual(pull.country_for("Ireland"), "Ireland")
			self.assertIsNone(pull.country_for("Atlantis"))

	def test_import_and_title_edit_preserve_each_role(self):
		doc = self.start(ENGLISH, WORK.replace(UK, " wALes "), OTHER.replace("GB", "Scotland"))
		self.assertEqual([r.country for r in policy.address_versions(doc.name)], [UK] * 3)
		self.assertEqual(push.push_contact(self.account, doc.name), "unchanged")
		doc.designation = "New title"
		doc.save()
		self.assertEqual(push.push_contact(self.account, doc.name), "updated")
		self.assertEqual(
			{a["country"] for a in self.remote(self.href).addresses}, {"England", " wALes ", "Scotland"}
		)
		self.assertEqual(push.push_contact(self.account, doc.name), "unchanged")
		self.assertEqual(len(FakeServer.calls), 1)

	def test_legacy_default_country_preserves_accepted_nation(self):
		doc = self.start(ENGLISH)
		frappe.db.set_value("Address", doc.address, "country", UK)
		self.assertEqual(push.push_contact(self.account, doc.name), "unchanged")
		self.assertFalse(FakeServer.calls)

	def test_actual_move_uses_new_nation_and_preserves_history(self):
		doc = self.start(ENGLISH)
		previous = doc.address
		self.edit(ENGLISH, WELSH)
		(item,) = self.options()
		self.assertIn("Record move", item["actions"])
		self.assertEqual(item["previous"][0]["country"], "England")
		self.assertEqual(item["incoming"][0]["country"], "Wales")
		self.assertEqual(self.decide("Record move"), "Resolved")
		self.assertNotEqual(doc.reload().address, previous)
		self.assertEqual(frappe.db.get_value("Address", doc.address, "country"), UK)
		self.assertTrue(frappe.db.get_value("Address", previous, "disabled"))
		self.assertTrue(frappe.get_doc("Address", previous).has_link("Contact", doc.name))
		self.assertEqual([a["country"] for a in push.card_from_contact(doc).addresses], ["Wales"])
		self.assertEqual(push.push_contact(self.account, doc.name), "unchanged")
		self.pull()
		self.assertFalse(policy.pending(self.account))

	def test_only_country_label_changes_without_creating_or_rewriting_address(self):
		doc = self.start(ENGLISH)
		before = frappe.get_doc("Address", doc.address).as_dict()
		self.edit(";England", ";Wales")
		(item,) = self.options()
		self.assertEqual(item["actions"], ["Keep Frappe", "Accept country label"])
		self.assertRaises(frappe.ValidationError, self.decide, "Record move")
		self.assertEqual(self.decide("Accept country label"), "Resolved")
		self.assertEqual(frappe.get_doc("Address", doc.reload().address).as_dict(), before)
		self.assertEqual(policy.active_addresses(doc.name), [doc.address])
		self.assertIn(";Wales", doc.carddav_raw)
		self.assertEqual(push.push_contact(self.account, doc.name), "unchanged")
		self.assertFalse(FakeServer.calls)

	def test_mixed_review_recognises_country_label_and_correction(self):
		doc = self.start(ENGLISH, WORK)
		self.edit(";England", ";Northern Ireland", False)
		self.edit("50 Business", "51 Business")
		items = self.options()
		self.assertEqual({i["slot"] for i in items}, {"home", "work"})
		choices = {
			i["key"]: "Accept country label" if i["slot"] == "home" else "Correct address" for i in items
		}
		row = self.row()
		self.assertEqual(
			policy.decide(row.name, "Review addresses", str(row.modified), json.dumps(choices)), "Resolved"
		)
		self.assertEqual(len(policy.active_addresses(doc.name)), 2)
		self.assertEqual(push.push_contact(self.account, doc.name), "unchanged")

	def test_nation_omission_is_not_equivalent_to_default(self):
		doc = self.start(ENGLISH)
		self.edit(";England", ";", False)
		doc.designation = "Changed"
		doc.save()
		self.assertEqual(push.push_contact(self.account, doc.name), "review")
		self.assertIn("addresses", json.loads(self.row().changes))
		self.assertFalse(FakeServer.calls)

	def test_local_move_cannot_carry_england_to_cardiff(self):
		doc = self.start(ENGLISH)
		frappe.db.set_value("Address", doc.address, {"city": "Cardiff", "pincode": "CF10 1AA"})
		self.assertNotEqual(push.card_from_contact(doc).addresses[0]["country"], "England")
		self.blocked(doc)

	def test_real_country_edit_to_foreign_country_is_exported(self):
		doc = self.start(ENGLISH)
		frappe.db.set_value("Address", doc.address, "country", "France")
		self.assertEqual(push.push_contact(self.account, doc.name), "updated")
		self.assertEqual(self.remote(self.href).addresses[0]["country"], "France")

	def test_unrelated_work_correction_leaves_home_nation_intact(self):
		doc = self.start(ENGLISH, WORK)
		work = next(r.name for r in policy.address_versions(doc.name) if r.carddav_type == "work")
		frappe.db.set_value("Address", work, "address_line1", "55 Business Road")
		self.assertEqual(push.push_contact(self.account, doc.name), "updated")
		self.assertEqual(
			{a["type"]: a["country"] for a in self.remote(self.href).addresses},
			{"home": "England", "work": UK},
		)

	def test_unrecognised_legacy_value_blocks_unrelated_write(self):
		doc = self.start(HOME.replace(UK, "Atlantis"))
		frappe.db.set_value("Address", doc.address, "country", UK)
		doc.designation = "New title"
		doc.save()
		self.blocked(doc)
		self.assertIn("Atlantis", doc.reload().carddav_raw)
		self.edit("Atlantis", UK)
		self.assertFalse(policy.pending(self.account))
		self.assertEqual(push.push_contact(self.account, doc.name), "updated")

	def test_single_preview_also_protects_unknown_country(self):
		doc = self.start(HOME.replace(UK, "Atlantis"))
		frappe.db.set_value("Address", doc.address, "country", UK)
		frappe.db.set_value(policy.ACCOUNT, self.account, "push_enabled", 0)
		with patch.object(frappe.db, "commit"), patch.object(frappe.db, "rollback"):
			self.assertRaisesRegex(CardDAVError, "country", single.push_one, self.account, doc.name)
		self.assertFalse(FakeServer.calls)
		self.assertFalse(write_intent.has_unresolved(self.account))

	def test_audit_distinguishes_unknown_country_hold(self):
		doc = self.start(ENGLISH, WORK.replace(UK, "Atlantis"))
		for row in policy.address_versions(doc.name):
			frappe.db.set_value("Address", row.name, "country", UK)
		frappe.db.set_value(policy.ACCOUNT, self.account, "push_enabled", 0)
		audit = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/audit_carddav_export.py"))[
			"audit"
		]
		self.assertEqual(
			audit(self.account),
			dict(
				linked=1, matching=0, differing=1, addresses=1, address_country=1, unrecognised_country_hold=1
			),
		)

	def test_reject_label_only_action_on_real_move(self):
		doc = self.start(ENGLISH)
		self.edit(ENGLISH, WELSH)
		self.assertRaises(frappe.ValidationError, self.decide, "Accept country label")
		self.assertEqual(policy.active_addresses(doc.name), [doc.address])
		self.assertTrue(policy.pending(self.account))

	def test_legacy_unknown_unchanged_blank_survives_other_edits(self):
		doc = self.start(HOME.replace(UK, "Atlantis"))
		self.assertFalse(frappe.db.get_value("Address", doc.address, "country"))
		doc.designation = "New title"
		doc.save()
		self.assertEqual(push.push_contact(self.account, doc.name), "updated")
		self.assertEqual(self.remote(self.href).addresses[0]["country"], "Atlantis")

	def test_changed_unit_or_region_alone_does_not_reuse_stale_nation(self):
		doc = self.start(ENGLISH)
		frappe.db.set_value("Address", doc.address, "state", "New region")
		self.assertNotEqual(push.card_from_contact(doc).addresses[0]["country"], "England")
		self.blocked(doc)

	def test_configured_country_takes_precedence(self):
		get_all = frappe.get_all

		def countries(doctype, *args, **kwargs):
			if doctype == "Country":
				return [frappe._dict(name=UK, code="GB"), frappe._dict(name="Wales", code="XW")]
			return get_all(doctype, *args, **kwargs)

		with patch.object(frappe, "get_all", countries), patch.dict(frappe.flags, carddav_cache={}):
			self.assertEqual(pull.country_for("Wales"), "Wales")
			self.assertIsNone(pull.uk_nation("Wales"))
			self.assertEqual(pull.country_for("England"), UK)
