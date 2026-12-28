import json
from unittest.mock import patch

import frappe

from davsync import settings
from davsync.carddav import policy, push, vcard
from davsync.tests.helpers import make_contact, tag
from davsync.tests.test_contacts import FakeServer
from davsync.tests.test_policy import PolicyCase

HOME = "ADR;TYPE=HOME:;;30 Test Road;Chester;;CH1 1AA;United Kingdom"
WORK = "ADR;TYPE=WORK:;;50 Business Road;Chester;;CH2 1AA;United Kingdom"
OTHER = "ADR;TYPE=OTHER:;;70 Other Road;Chester;;CH3 1AA;GB"


class TestMultipleAddresses(PolicyCase):
	def setUp(self):
		super().setUp()
		self.enterContext(patch.object(settings, "default_country", return_value="United Kingdom"))
		self.enterContext(patch("davsync.carddav.pull.default_country", return_value="United Kingdom"))

	def options(self):
		row = self.row()
		return policy.address_options(row.name, str(row.modified))["items"]

	def submit(self, **choices):
		items = self.options()
		self.assertCountEqual(choices, [item["slot"] for item in items])
		payload = {item["key"]: choices[item["slot"]] for item in items}
		row = self.row()
		return policy.decide(row.name, "Review addresses", str(row.modified), json.dumps(payload))

	def rows(self, doc):
		return {r.carddav_type: r.name for r in policy.address_versions(doc.name) if not r.disabled}

	def select(self, doc, label):
		selected = self.rows(doc)[label]
		frappe.db.set_value("Contact", doc.name, "address", selected)
		doc.reload()
		return selected

	def assert_stable(self, doc):
		self.assertEqual(push.push_contact(self.account, doc.name), "unchanged")
		self.assertFalse(self.pull()["failed"])
		self.assertFalse(policy.pending(self.account))
		self.assertFalse(FakeServer.calls)

	def test_pending_home_plus_business(self):
		doc = self.start(HOME)
		old = doc.address
		self.edit(HOME, HOME + "\r\n" + WORK.removesuffix("United Kingdom"))
		# The deployed version stored just the two lists, without a plan or IDs.
		self.assertEqual(set(json.loads(self.row().changes)["addresses"]), {"incoming", "frappe"})
		[item] = self.options()
		self.assertEqual((item["state"], item["slot"]), ("added", "work"))
		self.assertEqual(item["actions"], ["Keep Frappe", "Add address"])
		for action in ("Accept", "Record move", "Correct address", "Remove address"):
			self.assertRaises(frappe.ValidationError, self.decide, action)
		self.assertEqual(self.decide("Add address"), "Resolved")
		self.assertEqual(doc.reload().address, old)
		self.assertEqual(len(policy.active_addresses(doc.name)), 2)
		work = frappe.get_doc("Address", self.rows(doc)["work"])
		self.assertEqual((work.address_type, work.country), ("Office", "United Kingdom"))
		self.assert_stable(doc)

	def test_three_types_reordered_and_default_country_omitted(self):
		doc = self.start(HOME, WORK, OTHER)
		before = self.rows(doc)
		self.assertEqual(set(before), {"home", "work", "other"})
		self.assertFalse(doc.address)
		self.edit(
			"\r\n".join([HOME, WORK, OTHER]), "\r\n".join([OTHER, HOME.removesuffix("United Kingdom"), WORK])
		)
		self.assertEqual(self.rows(doc), before)
		self.assert_stable(doc)

	def test_change_business_without_touching_selected_home(self):
		doc = self.start(HOME, WORK, OTHER)
		old = self.select(doc, "home")
		before = self.rows(doc)
		self.edit("50 Business", "51 Business")
		self.assertEqual(self.decide("Correct address"), "Resolved")
		self.assertEqual(before, self.rows(doc))
		self.assertEqual(doc.reload().address, old)
		self.assertEqual(frappe.db.get_value("Address", before["work"], "address_line1"), "51 Business Road")
		self.assert_stable(doc)

	def test_unselected_move_keeps_selection(self):
		doc = self.start(HOME, WORK, OTHER)
		selected = self.select(doc, "home")
		before = self.rows(doc)
		self.edit("70 Other", "72 Other")
		self.decide("Record move")
		self.assertEqual(doc.reload().address, selected)
		self.assertEqual(self.rows(doc)["work"], before["work"])
		self.assertTrue(frappe.db.get_value("Address", before["other"], "disabled"))
		self.assert_stable(doc)

	def test_add_two_first_addresses_leaves_selection_open(self):
		doc = self.start()
		self.edit("END:VCARD", WORK + "\r\n" + OTHER + "\r\nEND:VCARD")
		self.assertRaises(frappe.ValidationError, self.decide, "Add address")
		self.submit(work="Add address", other="Add address")
		self.assertEqual(set(self.rows(doc)), {"work", "other"})
		self.assertFalse(doc.reload().address)
		self.assert_stable(doc)

	def test_mixed_move_correct_add(self):
		doc = self.start(HOME, WORK, "TITLE:Before")
		old = self.select(doc, "home")
		work = self.rows(doc)["work"]
		self.edit("30 Test", "31 Test", False)
		self.edit("50 Business", "52 Business", False)
		self.edit("TITLE:Before", OTHER + "\r\nTITLE:After")
		self.submit(home="Record move", work="Correct address", other="Add address")
		rows = self.rows(doc)
		self.assertEqual(rows["work"], work)
		self.assertNotEqual(rows["home"], old)
		self.assertEqual(doc.reload().address, rows["home"])
		self.assertEqual(doc.designation, "After")
		self.assertTrue(frappe.get_doc("Address", old).has_link("Contact", doc.name))
		self.assert_stable(doc)

	def test_two_moves_and_removal_preserve_all_history(self):
		doc = self.start(HOME, WORK, OTHER)
		old = self.select(doc, "work")
		before = self.rows(doc)
		other = make_contact(tag(), address=before["other"])
		self.edit("30 Test", "31 Test", False)
		self.edit("50 Business", "52 Business", False)
		self.edit(OTHER + "\r\n", "")
		self.assertEqual(
			self.submit(home="Record move", work="Record move", other="Remove address"), "Resolved"
		)
		self.assertNotEqual(doc.reload().address, old)
		self.assertEqual(doc.address, self.rows(doc)["work"])
		self.assertFalse(frappe.db.get_value("Address", other.reload().address, "disabled"))
		self.assertEqual(other.address, before["other"])
		for name in before.values():
			self.assertTrue(frappe.get_doc("Address", name).has_link("Contact", doc.name))
			self.assertEqual(
				frappe.db.count(policy.REVIEW, {"previous_address": name, "moved_contact": doc.name}), 1
			)
		self.assertEqual(
			{a["street"] for a in push.card_from_contact(doc).addresses}, {"31 Test Road", "52 Business Road"}
		)
		self.assert_stable(doc)

	def test_selected_address_removed_explicitly(self):
		doc = self.start(HOME, WORK)
		home = self.select(doc, "home")
		work = self.rows(doc)["work"]
		self.edit(HOME + "\r\n", "")
		[item] = self.options()
		self.assertEqual(item["actions"], ["Keep Frappe", "Remove address"])
		self.assertEqual(doc.reload().address, home)
		self.assertRaises(frappe.ValidationError, self.decide, "Accept")
		self.decide("Remove address")
		self.assertFalse(doc.reload().address)
		self.assertEqual(policy.active_addresses(doc.name), [work])
		self.assertTrue(frappe.db.get_value("Address", home, "disabled"))
		frappe.db.set_value("Address", home, "disabled", 0)
		self.assert_stable(doc)

	def test_remove_last_keeps_shared_record_and_link(self):
		doc = self.start(HOME)
		other = make_contact(tag(), address=doc.address)
		self.edit(HOME + "\r\n", "")
		self.decide("Remove address")
		self.assertFalse(policy.active_addresses(doc.name))
		self.assertFalse(frappe.db.get_value("Address", other.address, "disabled"))
		self.assertTrue(frappe.get_doc("Address", other.address).has_link("Contact", doc.name))
		self.assert_stable(doc)

	def test_keep_one_and_accept_another(self):
		doc = self.start(HOME, WORK)
		before = self.rows(doc)
		self.edit(HOME + "\r\n", "", False)
		self.edit("50 Business", "53 Business")
		self.submit(home="Keep Frappe", work="Correct address")
		self.assertEqual(self.rows(doc), before)
		self.assertFalse(doc.reload().carddav_synced_at)
		self.assertFalse(self.pull()["failed"])
		self.assertFalse(policy.pending(self.account))
		self.assertFalse(FakeServer.calls)
		self.assertEqual(push.push_contact(self.account, doc.name), "updated")
		self.assertEqual(
			{a["street"] for a in self.remote(self.href).addresses}, {"30 Test Road", "53 Business Road"}
		)

	def test_shared_correction_rejected_before_other_writes(self):
		doc = self.start(HOME, WORK)
		before = self.rows(doc)
		self.edit("30 Test", "33 Test", False)
		self.edit("50 Business", "53 Business")
		make_contact(tag(), address=before["work"])
		self.assertRaises(frappe.ValidationError, self.submit, home="Record move", work="Correct address")
		self.assertEqual(self.rows(doc), before)
		self.assertEqual(self.row().status, "Pending")
		self.submit(home="Correct address", work="Record move")
		self.assertFalse(frappe.db.get_value("Address", before["work"], "disabled"))
		self.assert_stable(doc)

	def test_stale_and_forged_decisions(self):
		doc = self.start(HOME, WORK)
		before = self.rows(doc)
		self.edit("30 Test", "33 Test", False)
		self.edit("50 Business", "53 Business")
		row = self.row()
		version = str(row.modified)
		payload = {item["key"]: "Record move" for item in self.options()}
		for data in (
			"{",
			"[]",
			"{}",
			json.dumps({**payload, "extra": "Keep Frappe"}),
			json.dumps(dict.fromkeys(payload, "Remove address")),
		):
			self.assertRaises(
				frappe.ValidationError, policy.decide, row.name, "Review addresses", version, data
			)
		frappe.db.set_value("Address", before["home"], "address_line1", "Local change")
		self.assertTrue(policy.address_options(row.name, version)["stale"])
		self.assertEqual(policy.decide(row.name, "Review addresses", version, json.dumps(payload)), "refresh")
		self.assertRaises(
			frappe.ValidationError, policy.decide, row.name, "Review addresses", version, json.dumps(payload)
		)
		self.assertEqual(self.rows(doc), before)
		self.assertFalse(FakeServer.calls)

	def test_repeated_type_not_matched_by_order(self):
		doc = self.start(HOME, WORK)
		before = self.rows(doc)
		self.edit(HOME, HOME.replace("30 Test", "31 Test") + "\r\n" + HOME.replace("30 Test", "32 Test"))
		[item] = self.options()
		self.assertEqual(item["actions"], ["Keep Frappe"])
		for action in ("Add address", "Correct address", "Record move"):
			self.assertRaises(frappe.ValidationError, self.decide, action)
		self.assertEqual(self.rows(doc), before)

	def test_distinct_units_same_postcode_and_untyped_other(self):
		work = HOME.replace("TYPE=HOME", "TYPE=PREF,WORK").replace("Test Road", r"Test Road\nFlat 2")
		doc = self.start(HOME, work, OTHER.replace(";TYPE=OTHER", ""))
		self.assertEqual(len(policy.active_addresses(doc.name)), 3)
		self.assertEqual(
			frappe.db.get_value("Address", self.rows(doc)["pref,work"], "address_type"), "Office"
		)
		self.edit("70 Other", "79 Other")
		self.assertEqual(self.options()[0]["slot"], "other")
		self.decide("Correct address")
		self.assert_stable(doc)

	def test_local_conflict_is_not_overwritten_by_unrelated_add(self):
		doc = self.start(HOME, WORK)
		home = self.select(doc, "home")
		frappe.db.set_value("Address", home, "city", "Local")
		self.edit("30 Test", "34 Test", False)
		self.edit(WORK, WORK + "\r\n" + OTHER)
		self.assertEqual(self.row().reason, "Conflict")
		self.assertRaises(frappe.ValidationError, self.submit, home="Record move", other="Add address")
		self.submit(home="Keep Frappe", other="Add address")
		self.assertEqual(frappe.db.get_value("Address", home, "city"), "Local")
		self.assertEqual(len(policy.active_addresses(doc.name)), 3)

	def test_invalid_other_does_not_block_valid_addition(self):
		doc = self.start(HOME)
		self.edit(HOME, "\r\n".join([HOME, WORK, OTHER.replace(";GB", ";Atlantis")]))
		self.assertRaises(frappe.ValidationError, self.submit, other="Add address", work="Add address")
		self.submit(other="Keep Frappe", work="Add address")
		self.assertEqual(set(self.rows(doc)), {"home", "work"})

	def test_business_alias_and_label_only_reclassification(self):
		doc = self.start(HOME)
		self.edit("TYPE=HOME", "TYPE=BUSINESS")
		self.assertEqual(vcard.parse(FakeServer.cards[self.href][1]).addresses[0]["type"], "work")
		self.assertTrue(all(item["actions"] == ["Keep Frappe"] for item in self.options()))
		self.assertEqual(policy.active_addresses(doc.name), [doc.address])

	def test_identical_independent_edit_needs_no_proposal(self):
		doc = self.start(HOME, WORK)
		before = self.rows(doc)
		frappe.db.set_value("Address", before["work"], "address_line1", "51 Business Road")
		self.edit("50 Business", "51 Business")
		self.assertFalse(policy.pending(self.account))
		self.assertEqual(self.rows(doc), before)
		self.assert_stable(doc)

	def test_empty_adr_is_explicit_removal(self):
		doc = self.start(HOME, WORK)
		home = self.select(doc, "home")
		self.edit(WORK, "ADR;TYPE=WORK:;;;;;;")
		self.assertEqual(self.options()[0]["state"], "removed")
		self.decide("Remove address")
		self.assertEqual(doc.reload().address, home)
		self.assertEqual(policy.active_addresses(doc.name), [home])
		self.assert_stable(doc)

	def test_duplicate_location_across_roles_is_not_lost_on_unrelated_push(self):
		doc = self.start(HOME, HOME.replace("TYPE=HOME", "TYPE=WORK"))
		self.assertEqual(len(policy.active_addresses(doc.name)), 1)
		doc.designation = "New"
		doc.save()
		self.assertEqual(push.push_contact(self.account, doc.name), "updated")
		self.assertCountEqual([a["type"] for a in self.remote(self.href).addresses], ["home", "work"])
		self.edit("TYPE=HOME:;;30", "TYPE=HOME:;;35")
		self.assertRaises(frappe.ValidationError, self.decide, "Correct address")
		self.assertRaises(frappe.ValidationError, self.decide, "Record move")

	def test_multi_remote_changed_after_preview(self):
		doc = self.start(HOME, WORK)
		before = self.rows(doc)
		self.edit("30 Test", "31 Test", False)
		self.edit("50 Business", "51 Business")
		choices = {item["key"]: "Record move" for item in self.options()}
		row = self.row()
		self.edit("31 Test", "32 Test", False)
		self.assertRaises(
			frappe.ValidationError,
			policy.decide,
			row.name,
			"Review addresses",
			str(row.modified),
			json.dumps(choices),
		)
		self.assertEqual(self.rows(doc), before)
		self.assertEqual(row.reload().status, "Pending")
		self.assertFalse(FakeServer.calls)

	def test_local_business_change_preserves_its_country_spelling(self):
		doc = self.start(HOME.removesuffix("United Kingdom"), WORK.replace("United Kingdom", "GB"))
		frappe.db.set_value("Address", self.rows(doc)["work"], "address_line1", "58 Business Road")
		self.assertEqual(push.push_contact(self.account, doc.name), "updated")
		self.assertEqual(
			{a["type"]: a["country"] for a in self.remote(self.href).addresses}, {"home": "", "work": "GB"}
		)

	def test_unknown_label_is_not_a_replacement_for_other(self):
		doc = self.start(OTHER)
		self.edit(OTHER, OTHER.replace("TYPE=OTHER", "TYPE=X-CABIN").replace("70 Other", "90 Cabin"))
		self.assertRaises(frappe.ValidationError, self.decide, "Record move")
		self.assertRaises(frappe.ValidationError, self.decide, "Correct address")
		self.assertTrue(all("Record move" not in item["actions"] for item in self.options()))
		self.assertEqual(policy.active_addresses(doc.name), [doc.address])

	def test_first_home_preserves_indirect_billing(self):
		doc = self.start()
		bill = frappe.get_doc(doctype="Address", address_title=tag(), address_type="Billing",
			address_line1="8 Accounts Road", city="Chester", country="United Kingdom").insert()
		frappe.db.set_value("Contact", doc.name, "address", bill.name)
		self.edit("END:VCARD", HOME + "\r\nEND:VCARD")
		self.decide("Add address")
		self.assertEqual(doc.reload().address, bill.name)

	def test_shipping_is_never_a_personal_target(self):
		from davsync.carddav import address_review

		doc = self.start(OTHER)
		self.edit("70 Other", "74 Other")
		[item] = self.options()
		item["decision"] = address_review.MOVE
		frappe.db.set_value("Contact", doc.name, "address", None)
		doc.reload()
		frappe.db.set_value("Address", item["target"], {"address_type": "Shipping", "carddav_type": ""})
		incoming = vcard.parse(FakeServer.cards[self.href][1]).addresses
		self.assertFalse(any(i["target"] for i in address_review.plan(doc, incoming)))
		self.assertRaises(frappe.ValidationError, address_review.check_target, doc, item)

	def test_first_home_with_no_preference(self):
		doc = self.start()
		self.edit("END:VCARD", HOME + "\r\nEND:VCARD")
		self.decide("Add address")
		self.assertEqual(doc.reload().address, self.rows(doc)["home"])

	def test_locked_target_rechecks_personal_slot_and_commercial_role(self):
		from davsync.carddav import address_review

		doc = self.start(HOME)
		self.edit("30 Test", "35 Test")
		[item] = self.options()
		for kind, label in (("Billing", "home"), ("Shipping", ""), ("Office", "work")):
			frappe.db.set_value("Address", item["target"], {"address_type": kind, "carddav_type": label})
			for action in (address_review.CORRECT, address_review.MOVE):
				with self.subTest(kind=kind, action=action), self.assertRaises(frappe.ValidationError):
					address_review.check_target(doc, dict(item, decision=action))
