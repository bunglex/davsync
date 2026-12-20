"""Use synthetic imported cards. Never infer equality from an unmodified Contact timestamp."""

import runpy
from pathlib import Path
from unittest.mock import patch

import frappe

from davsync.carddav import policy, pull, push, write_intent
from davsync.carddav.client import CardDAVError
from davsync.tests.helpers import tag
from davsync.tests.test_contacts import FakeServer
from davsync.tests.test_multi_address import HOME, OTHER, WORK
from davsync.tests.test_policy import PolicyCase

PHONES = (
	"TEL;TYPE=HOME:020 7946 0123",
	"item4.TEL;TYPE=WORK;VALUE=uri:tel:+442079460123",
	"item4.X-ABLabel:_$!<Work>!$_",
)

OFFICE = r"ADR;TYPE=WORK:Box 1;Floor 2;10 Road\nSuite 5\nUnit 6; Chester ;;CH1 1AA;GB"


class TestContactRoundTrip(PolicyCase):
	def setUp(self):
		super().setUp()
		key = tag()
		self.emails = (
			f"EMAIL;TYPE=HOME;PREF=1:Desk{key}@example.test",
			f"EMAIL;TYPE=WORK:desk{key}@example.test",
		)
		self.enterContext(patch.object(pull, "phone_region", return_value="GB"))
		self.enterContext(patch.object(pull, "default_country", return_value="United Kingdom"))

	def unchanged(self, doc):
		self.assertEqual(push.push_contact(self.account, doc.name), "unchanged")
		self.assertFalse(FakeServer.calls)
		self.assertFalse(write_intent.has_unresolved(self.account))

	def assert_only(self, doc, before, after):
		original = doc.carddav_raw
		self.assertIn(before, original)
		self.assertEqual(push.push_contact(self.account, doc.name), "updated")
		self.assertTrue(push.same_card(original.replace(before, after), doc.reload().carddav_raw))
		self.assertEqual(push.push_contact(self.account, doc.name), "unchanged")
		self.assertEqual(len(FakeServer.calls), 1)

	def test_duplicate_channels_survive_untouched_and_unrelated_edit(self):
		doc = self.start(*PHONES, *self.emails, "TITLE:Before", "X-OPAQUE:untouched", WORK)
		self.assertEqual((len(doc.phone_nos), len(doc.email_ids)), (1, 1))
		self.unchanged(doc)
		doc.designation = "After"
		doc.save()
		self.assert_only(doc, "TITLE:Before", "TITLE:After")

	def test_edit_distinct_number_in_same_group(self):
		doc = self.start(*PHONES, "TEL;TYPE=CELL:+447700900001")
		doc.phone_nos[-1].phone = "+447700900002"
		doc.save()
		self.assert_only(doc, "+447700900001", "+447700900002")

	def test_edit_distinct_email_in_same_group(self):
		doc = self.start(*self.emails, "EMAIL;TYPE=OTHER:old@example.test")
		doc.email_ids[-1].email_id = "new@example.test"
		doc.save()
		self.assert_only(doc, "old@example.test", "new@example.test")

	def test_multiple_unparsed_numbers_keep_individual_types_and_whitespace(self):
		doc = self.start("TEL;TYPE=HOME: 123 ext 2 ", "TEL;TYPE=WORK:123 ext 2", "TEL;TYPE=CELL: ")
		self.unchanged(doc)

	def test_ambiguous_local_edit_cannot_drop_multiple_remote_slots(self):
		doc = self.start(*PHONES, *self.emails)
		doc.phone_nos[0].phone = "+447700900002"
		doc.save()
		self.assertRaises(CardDAVError, push.push_contact, self.account, doc.name)
		self.assertFalse(FakeServer.calls)
		self.assertFalse(write_intent.has_unresolved(self.account))

	def test_ambiguous_email_deletion_is_blocked(self):
		doc = self.start(*self.emails)
		doc.set("email_ids", [])
		doc.save()
		self.assertRaises(CardDAVError, push.push_contact, self.account, doc.name)
		self.assertFalse(FakeServer.calls)
		self.assertFalse(write_intent.has_unresolved(self.account))

	def test_clear_unique_phone_and_email_is_still_an_edit(self):
		doc = self.start("TEL;TYPE=CELL:+447700900002", "EMAIL:clear@example.test")
		doc.set("phone_nos", [])
		doc.set("email_ids", [])
		doc.save()
		self.assertEqual(push.push_contact(self.account, doc.name), "updated")
		self.assertEqual((self.remote(self.href).phones, self.remote(self.href).emails), ([], []))

	def test_name_whitespace_and_original_display_name(self):
		doc = self.start("ORG:  Studio  ;Team", "TITLE: Director ", HOME)
		self.edit("N:Example;Alice", "N: Example ; Alice ", False)
		self.edit("FN:Alice Example", "FN:Example / Alice")
		self.decide("Accept")
		doc.reload()
		self.unchanged(doc)
		frappe.db.set_value("Address", doc.address, "city", "York")
		self.assert_only(doc, ";Chester;", ";York;")

	def test_untouched_multiple_singletons_are_not_collapsed(self):
		doc = self.start("ORG:First;A", "ORG:Last;B", "TITLE:One", "TITLE:Two")
		self.unchanged(doc)

	def test_postal_edit_preserves_unedited_components(self):
		doc = self.start(OFFICE, HOME, *PHONES)
		work = next(row.name for row in policy.address_versions(doc.name) if row.carddav_type == "work")
		frappe.db.set_value("Address", work, "pincode", "CH1 2AB")
		self.assert_only(doc, ";CH1 1AA;GB", ";CH1 2AB;GB")

	def test_unrelated_edit_after_sanitised_import(self):
		doc = self.start("TITLE:Before", "ORG:Studio <A>", WORK.replace("Chester", "Chester <West>"))
		self.assertNotIn("<", doc.company_name)
		self.unchanged(doc)
		doc.designation = "After"
		doc.save()
		self.assert_only(doc, "TITLE:Before", "TITLE:After")

	def test_history_excluded_and_missing_country_preserved(self):
		doc = self.start(*PHONES, *self.emails, HOME.removesuffix("United Kingdom"), WORK, OTHER)
		self.edit(OTHER + "\r\n", "")
		self.decide("Remove address")
		doc.reload()
		self.unchanged(doc)
		work = next(row.name for row in policy.address_versions(doc.name) if row.carddav_type == "work")
		frappe.db.set_value("Address", work, "address_line1", "60 Business Road")
		self.assert_only(doc, "50 Business Road", "60 Business Road")
		self.assertNotIn("70 Other Road", doc.carddav_raw)

	def test_incoming_edit_does_not_schedule_spurious_write(self):
		doc = self.start(*PHONES, *self.emails, "TITLE:Before")
		frappe.db.set_value(policy.ACCOUNT, self.account, "auto_title", 1)
		with patch.object(push, "enqueue_push") as enqueue:
			self.edit("TITLE:Before", "TITLE:After")
			enqueue.assert_not_called()
		self.assertEqual(doc.reload().designation, "After")
		self.assertTrue(doc.carddav_synced_at)
		self.unchanged(doc)

	def test_postcode_edit_preserves_omitted_country_and_raw_suite(self):
		doc = self.start(r"ADR;TYPE=HOME:PO 1;Floor, 2;Flat 1\NRoad;Chester;;CH1 1AA")
		frappe.db.set_value("Address", doc.address, "pincode", "CH1 2AB")
		self.assert_only(doc, "CH1 1AA", "CH1 2AB")

	def test_relabelling_one_number_keeps_original_spelling(self):
		doc = self.start("TEL;TYPE=HOME:020 7946 0123")
		doc.phone_nos[0].carddav_type = "work"
		doc.save()
		self.assert_only(doc, "TYPE=HOME", "TYPE=WORK")

	def test_actual_name_change_updates_formatted_name_and_preserves_org(self):
		doc = self.start(*PHONES, "ORG:Studio;Unit")
		doc.first_name = "Alex"
		doc.save()
		self.assertEqual(push.push_contact(self.account, doc.name), "updated")
		self.assertEqual(self.remote(self.href).fn, "Alex Example")
		self.assertIn("ORG:Studio;Unit", doc.reload().carddav_raw)
		self.assertEqual(len(self.remote(self.href).phones), 2)

	def test_case_sensitive_address_edit_is_exported(self):
		doc = self.start(HOME, WORK)
		work = next(row.name for row in policy.address_versions(doc.name) if row.carddav_type == "work")
		frappe.db.set_value("Address", work, "city", "CHESTER")
		self.assert_only(doc, WORK, WORK.replace("Chester", "CHESTER"))

	def test_unrelated_edit_cannot_revive_a_disabled_address(self):
		doc = self.start(HOME, WORK, *PHONES)
		work = next(row.name for row in policy.address_versions(doc.name) if row.carddav_type == "work")
		frappe.db.set_value("Address", work, "disabled", 1)
		self.assertEqual([a["type"] for a in push.card_from_contact(doc).addresses], ["home"])

	def test_audit_rejects_enabled_push_and_counts_only_differences(self):
		audit = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/audit_carddav_export.py"))[
			"audit"
		]
		doc = self.start(*PHONES, *self.emails, HOME, WORK, OTHER)
		self.assertRaises(SystemExit, audit, self.account)
		frappe.db.set_value(policy.ACCOUNT, self.account, "push_enabled", 0)
		self.edit(OTHER + "\r\n", "")
		self.decide("Remove address")
		self.assertEqual(audit(self.account), {"linked": 1, "matching": 1, "differing": 0})
		rows = {row.carddav_type: row.name for row in policy.address_versions(doc.name)}
		frappe.db.set_value("Address", rows["work"], "address_line1", "60 Business Road")
		self.assertEqual(
			audit(self.account),
			dict(
				linked=1, matching=0, differing=1, addresses=1, address_street=1, address_diff_with_history=1
			),
		)
		self.assertFalse(FakeServer.calls)

	def test_audit_distinguishes_lost_values_from_duplicate_labels(self):
		audit = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/audit_carddav_export.py"))[
			"audit"
		]
		doc = self.start(*PHONES, *self.emails)
		frappe.db.set_value(policy.ACCOUNT, self.account, "push_enabled", 0)
		doc.set("email_ids", [])
		doc.set("phone_nos", [])
		doc.save()
		self.assertEqual(
			audit(self.account),
			dict(
				linked=1,
				matching=0,
				differing=1,
				emails=1,
				phones=1,
				fewer_emails=1,
				fewer_phones=1,
				missing_distinct_emails=1,
				missing_distinct_phones=1,
			),
		)
		self.assertFalse(FakeServer.calls)
