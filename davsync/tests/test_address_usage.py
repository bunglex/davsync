from unittest.mock import patch

import frappe

from davsync.carddav import address_usage, policy, pull, push
from davsync.tests.helpers import make_contact, tag
from davsync.tests.test_contacts import FakeServer
from davsync.tests.test_policy import HOME, PolicyCase


class TestAddressUsage(PolicyCase):
	def share(self, address, doctype, name):
		old = frappe.get_doc("Address", address)
		old.append("links", dict(link_doctype=doctype, link_name=name))
		old.save()

	def protected_move(self, doc):
		old = frappe.get_doc("Address", doc.address)
		links = [(row.name, row.link_doctype, row.link_name) for row in old.links]
		review = self.row()
		self.assertRaises(frappe.ValidationError, self.decide, "Correct address")
		self.assertEqual(doc.reload().address, old.name)
		self.assertEqual(review.reload().status, "Pending")
		self.assertEqual(self.decide("Record move"), "Resolved")
		self.assertNotEqual(doc.reload().address, old.name)
		self.assertFalse(old.reload().disabled)
		self.assertEqual(old.address_line1, "99 Example Road")
		self.assertEqual(links, [(row.name, row.link_doctype, row.link_name) for row in old.links])
		review.reload()
		self.assertEqual(review.moved_contact, doc.name)
		self.assertEqual(review.previous_address, old.name)
		self.assertEqual(review.new_address, doc.address)
		self.assertEqual(review.previous_link, links[0][0])
		self.assertEqual(policy.active_addresses(doc.name), [doc.address])
		self.assertEqual([a["street"] for a in push.card_from_contact(doc).addresses], ["100 Example Road"])
		self.assertFalse(FakeServer.calls)

	def test_other_contact_selection_without_backlink_after_review_queued(self):
		doc = self.start(HOME)
		self.edit("99 Example", "100 Example")
		other = make_contact(tag(), address=doc.address)
		old = doc.address
		self.protected_move(doc)
		self.assertEqual(other.reload().address, old)

	def test_non_contact_address_link_and_second_move(self):
		doc = self.start(HOME)
		first = doc.address
		self.share(first, "User", self.owner)
		self.edit("99 Example", "100 Example")
		self.protected_move(doc)
		second = doc.address
		self.edit("100 Example", "101 Example")
		self.assertEqual(self.decide("Record move"), "Resolved")
		self.assertFalse(frappe.db.get_value("Address", first, "disabled"))
		self.assertTrue(frappe.db.get_value("Address", second, "disabled"))
		self.assertEqual(policy.active_addresses(doc.name), [doc.reload().address])

	def test_reverse_dynamic_link_without_address_backlink(self):
		doc = self.start(HOME)
		other = make_contact(tag(), links=[dict(link_doctype="Address", link_name=doc.address)])
		old = doc.address
		self.edit("99 Example", "100 Example")
		self.protected_move(doc)
		self.assertEqual(other.reload().links[0].link_name, old)

	def test_direct_custom_reference_on_mover_is_not_its_address_selection(self):
		doc = self.start(HOME)
		frappe.db.set_value("Contact", doc.name, "company_name", doc.address)
		self.edit("99 Example", "100 Example")
		# Use a real column as an additional Link without committing DDL in the test transaction.
		fields = [
			*address_usage.get_link_fields("Address"),
			frappe._dict(parent="Contact", fieldname="company_name"),
		]
		with patch.object(address_usage, "get_link_fields", return_value=fields):
			self.protected_move(doc)

	def test_single_reference(self):
		doc = self.start(HOME)
		self.edit("99 Example", "100 Example")
		field = frappe._dict(parent="DAV Sync Settings", fieldname="location")
		original = frappe.db.get_singles_dict

		def singles(doctype, **kwargs):
			if doctype == field.parent:
				self.assertTrue(kwargs["for_update"])
				return {"location": doc.address}
			return original(doctype, **kwargs)

		with (
			patch.object(address_usage, "get_link_fields", return_value=[field]),
			patch.object(frappe.db, "get_singles_dict", side_effect=singles),
		):
			self.protected_move(doc)

	def test_adapter_protects_nonstandard_relationships(self):
		doc = self.start(HOME)
		self.edit("99 Example", "100 Example")
		old = doc.address
		with patch("davsync.carddav.adapter.ContactAdapter.address_in_use", return_value=True) as usage:
			self.protected_move(doc)
			usage.assert_called_with(old)

	def test_lookup_failure_never_means_private(self):
		doc = self.start(HOME)
		self.edit("99 Example", "100 Example")
		with patch.object(address_usage, "get_dynamic_links", side_effect=RuntimeError("unavailable")):
			for action in ("Correct address", "Record move"):
				self.assertRaises(RuntimeError, self.decide, action)
		self.assertEqual(policy.active_addresses(doc.name), [doc.address])
		self.assertEqual(self.row().status, "Pending")

	def test_last_resident_moves_after_first(self):
		doc = self.start(HOME)
		old = doc.address
		other_href = self.card("Second", "Resident")
		self.pull()
		other = self.contact_at(other_href)
		self.share(old, "Contact", other.name)
		frappe.db.set_value("Contact", other.name, "address", old)
		self.edit("99 Example", "100 Example")
		self.protected_move(doc)
		self.assertEqual(policy.active_addresses(other.name), [old])
		with (
			patch.object(push, "push_accounts", return_value=[self.account]),
			patch.object(push, "defer") as enqueue,
		):
			push.on_address_update(frappe.get_doc("Address", old))
			enqueue.assert_called_once()
			self.assertEqual(enqueue.call_args.args[0], other.name)
		self.href = other_href
		self.edit("END:VCARD", HOME.replace("99 Example", "101 Example") + "\r\nEND:VCARD")
		self.assertRaises(frappe.ValidationError, self.decide, "Correct address")
		self.assertEqual(self.decide("Record move"), "Resolved")
		self.assertTrue(frappe.db.get_value("Address", old, "disabled"))
		self.assertEqual(policy.active_addresses(other.name), [other.reload().address])
		self.assertEqual(frappe.db.count(policy.REVIEW, {"previous_address": old}), 2)

	def test_private_history_survives_address_reactivation(self):
		doc = self.start(HOME)
		old = doc.address
		self.edit("99 Example", "100 Example")
		self.decide("Record move")
		frappe.db.set_value("Address", old, "disabled", 0)
		self.assertEqual(policy.active_addresses(doc.name), [doc.reload().address])
		self.assertEqual(push.push_contact(self.account, doc.name), "unchanged")
		self.assertFalse(FakeServer.calls)

	def test_shipping_and_preferred_addresses_are_retained(self):
		doc = self.start(HOME)
		frappe.db.set_value("Address", doc.address, dict(address_type="Shipping", is_shipping_address=1))
		self.edit("99 Example", "100 Example")
		old = doc.address
		review = self.row()
		for item in policy.address_options(review.name, str(review.modified))["items"]:
			self.assertFalse(item.get("target"))
			self.assertFalse({"Record move", "Correct address"} & set(item["actions"]))
		for action in ("Record move", "Correct address"):
			self.assertRaises(frappe.ValidationError, self.decide, action)
		self.assertEqual(doc.reload().address, old)
		self.assertFalse(frappe.get_doc("Address", old).disabled)
		self.assertEqual(review.reload().status, "Pending")

	def test_add_to_shared_then_add_again(self):
		doc = self.start(HOME)
		old = doc.address
		self.share(old, "User", self.owner)
		self.edit("99 Example", "100 Example")
		self.assertEqual(self.decide("Add address"), "Resolved")
		before = set(policy.active_addresses(doc.name))
		self.assertEqual(len(before), 2)
		self.edit("100 Example", "101 Example")
		self.assertRaises(frappe.ValidationError, self.decide, "Record move")
		self.assertRaises(frappe.ValidationError, self.decide, "Correct address")
		self.assertEqual(self.decide("Add address"), "Resolved")
		self.assertEqual(doc.reload().address, old)
		after = set(policy.active_addresses(doc.name))
		self.assertEqual(len(after), 3)
		self.assertTrue(before < after)
		self.assertTrue(frappe.get_doc("Address", old).has_link("User", self.owner))
		self.assertFalse(FakeServer.calls)

	def test_move_to_different_flat_at_same_postcode(self):
		doc = self.start(HOME)
		old = doc.address
		self.edit("Example Road", r"Example Road\nFlat 2")
		self.assertEqual(self.decide("Record move"), "Resolved")
		self.assertNotEqual(doc.reload().address, old)
		self.assertEqual(frappe.db.get_value("Address", doc.address, "address_line2"), "Flat 2")
		self.assertFalse(frappe.db.get_value("Address", old, "address_line2"))

	def test_shared_legacy_pull_neither_updates_nor_disables(self):
		doc = self.start(HOME)
		self.share(doc.address, "User", self.owner)
		address = push.card_from_contact(doc).addresses[0]
		for incoming in ([], [dict(address, country="France")]):
			self.assertRaises(
				frappe.ValidationError, pull.sync_addresses, "Contact", doc.name, doc.name, incoming, True
			)
		old = frappe.get_doc("Address", doc.address)
		self.assertFalse(old.disabled)
		self.assertEqual(old.country, "United Kingdom")

	def test_historical_row_reassigned_to_another_contact_is_current(self):
		doc = self.start(HOME)
		old = doc.address
		self.share(old, "User", self.owner)
		self.edit("99 Example", "100 Example")
		self.protected_move(doc)
		other = make_contact(tag())
		address = frappe.get_doc("Address", old)
		address.links[0].link_name = other.name
		address.save()
		self.assertEqual(policy.active_addresses(other.name), [old])

	def test_shared_move_with_push_disabled_and_mixed_fields(self):
		frappe.db.set_value(policy.ACCOUNT, self.account, "push_enabled", 0)
		doc = self.start(HOME, "TITLE:Original")
		old = doc.address
		self.share(old, "User", self.owner)
		self.edit("TITLE:Original", "TITLE:New", False)
		self.edit("99 Example", "100 Example")
		with patch.object(push, "defer") as enqueue:
			self.assertRaises(frappe.ValidationError, self.decide, "Correct address")
			self.assertEqual(doc.reload().designation, "Original")
			self.assertEqual(self.decide("Record move"), "Resolved")
			self.assertEqual(doc.reload().designation, "New")
			self.assertFalse(frappe.db.get_value(policy.ACCOUNT, self.account, "push_enabled"))
			enqueue.assert_not_called()
		self.assertFalse(FakeServer.calls)

	def test_add_does_not_recreate_the_same_physical_address(self):
		doc = self.start(HOME)
		self.edit("TYPE=HOME", "TYPE=WORK")
		self.assertRaises(frappe.ValidationError, self.decide, "Add address")
		self.assertRaises(frappe.ValidationError, self.decide, "Record move")
		self.assertEqual(policy.active_addresses(doc.name), [doc.address])

	def test_move_failure_rolls_back_history_selection_and_address(self):
		doc = self.start(HOME)
		old = doc.address
		self.edit("99 Example", "100 Example")
		frappe.db.savepoint("move_failure")
		try:
			with patch.object(push, "store", side_effect=RuntimeError("write failed")):
				self.assertRaises(RuntimeError, self.decide, "Record move")
		finally:
			# Simulate the request rollback after the exception reaches the caller.
			frappe.db.rollback(save_point="move_failure")
		self.assertEqual(doc.reload().address, old)
		self.assertEqual(policy.active_addresses(doc.name), [old])
		self.assertFalse(self.row().previous_link)
		self.assertFalse(FakeServer.calls)

	def test_removed_custom_doctype_does_not_block_private_move(self):
		doc = self.start(HOME)
		self.edit("99 Example", "100 Example")
		orphan = frappe._dict(parent=f"Removed {tag()}", fieldname="custom_location", issingle=None)
		fields = [orphan, *address_usage.get_link_fields("Address")]
		with patch.object(address_usage, "get_link_fields", return_value=fields):
			self.assertEqual(self.decide("Record move"), "Resolved")
		self.assertTrue(frappe.db.get_value("Address", doc.address, "disabled"))
