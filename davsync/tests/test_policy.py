from unittest.mock import patch

import frappe

from davsync.carddav import policy, push
from davsync.tests.test_contacts import ContactSyncCase, FakeServer

HOME = "ADR;TYPE=HOME:;;99 Example Road;Leeds;;LS1 1AA;United Kingdom"


class TestPolicy(ContactSyncCase):
	def setUp(self):
		super().setUp()
		frappe.db.set_value(policy.ACCOUNT, self.account, "frappe_authoritative", 1)

	def start(self, *fields):
		self.href = self.card("Alice", "Example", *fields)
		self.assertEqual(self.pull()["created"], 1)
		return self.contact_at(self.href)

	def edit(self, old, new, sync=True):
		text = FakeServer.cards[self.href][1]
		self.assertIn(old, text)
		FakeServer.cards[self.href] = FakeServer.new_etag(), text.replace(old, new)
		if sync:
			self.assertFalse(self.pull()["failed"])

	def row(self):
		return frappe.get_doc(policy.REVIEW, policy.pending(self.account))

	def decide(self, action):
		row = self.row()
		return policy.decide(row.name, action, str(row.modified))

	def test_move(self):
		doc = self.start(HOME)
		old = doc.address
		self.assertTrue(old)
		self.edit("99 Example", "100 Example")
		self.assertEqual(doc.reload().address, old)
		self.assertEqual(push.push_contact(self.account, doc.name), "review")
		self.assertEqual(self.decide("Record move"), "Resolved")
		self.assertNotEqual(doc.reload().address, old)
		self.assertTrue(frappe.db.get_value("Address", old, "disabled"))
		self.assertEqual(frappe.db.get_value("Address", doc.address, "address_line1"), "100 Example Road")

	def test_correction(self):
		doc = self.start(HOME)
		old = doc.address
		self.edit("99 Example", "100 Example")
		self.decide("Correct address")
		self.assertEqual(doc.reload().address, old)
		self.assertEqual(frappe.db.get_value("Address", old, "address_line1"), "100 Example Road")

	def test_shared(self):
		doc = self.start(HOME)
		other = self.card("B", "Example")
		self.pull()
		address = frappe.get_doc("Address", doc.address)
		address.append("links", dict(link_doctype="Contact", link_name=self.contact_at(other).name))
		address.save()
		self.edit("99 Example", "100 Example")
		for action in ("Correct address", "Record move"):
			self.assertRaises(frappe.ValidationError, self.decide, action)
		self.assertFalse(address.reload().disabled)

	def test_defaults(self):
		doc = self.start("EMAIL;TYPE=HOME:a@example.test", "TEL;TYPE=CELL:+441234567890")
		self.edit("a@example.test", "b@example.test")
		self.assertEqual(doc.reload().email_ids[0].email_id, "b@example.test")
		self.edit("1234567890", "1234567891")
		self.assertEqual(doc.reload().phone_nos[0].phone, "+441234567891")
		self.assertFalse(policy.pending(self.account))

	def test_disable_auto(self):
		frappe.db.set_value(policy.ACCOUNT, self.account, "auto_emails", 0)
		doc = self.start("EMAIL:a@example.test")
		self.edit("a@example.test", "b@example.test")
		self.assertEqual(doc.reload().email_ids[0].email_id, "a@example.test")
		self.decide("Accept")
		self.assertEqual(doc.reload().email_ids[0].email_id, "b@example.test")

	def test_conflict(self):
		doc = self.start("EMAIL:a@example.test")
		doc.email_ids[0].email_id = "local@example.test"
		doc.save()
		self.edit("a@example.test", "b@example.test")
		self.assertEqual(self.row().reason, "Conflict")
		self.decide("Keep Frappe")
		self.assertEqual(doc.reload().email_ids[0].email_id, "local@example.test")
		self.assertEqual(push.push_contact(self.account, doc.name), "updated")
		self.assertIn("local@example.test", FakeServer.cards[self.href][1])

	def test_mixed_and_stale(self):
		doc = self.start("EMAIL:mixed@example.test", HOME)
		self.edit("mixed@example.test", "b@example.test", False)
		self.edit("99 Example", "100 Example")
		self.assertEqual(doc.reload().email_ids[0].email_id, "mixed@example.test")
		row = self.row()
		doc.designation = "Local"
		doc.save()
		self.assertEqual(self.decide("Correct address"), "refresh")
		self.assertRaises(
			frappe.ValidationError, policy.decide, row.name, "Correct address", str(row.modified)
		)
		self.edit("100 Example", "101 Example", False)
		self.assertRaises(frappe.ValidationError, self.decide, "Correct address")

	def test_push_first(self):
		doc = self.start("TITLE:Original")
		self.edit("Original", "Changed", False)
		doc.designation = "Local"
		doc.save()
		self.assertEqual(push.push_contact(self.account, doc.name), "review")
		self.assertIn("TITLE:Changed", FakeServer.cards[self.href][1])
		self.assertEqual(self.row().reason, "Conflict")

	def test_deletion(self):
		doc = self.start()
		del FakeServer.cards[self.href]
		FakeServer.deleted.append(self.href)
		self.pull()
		self.assertFalse(doc.reload().archived)
		self.decide("Keep locally")
		self.assertTrue(doc.reload().exclude_from_address_book)
		self.assertFalse(doc.carddav_account)

	def test_duplicate(self):
		doc = self.start("EMAIL:duplicate@example.test")
		self.card("Alice", "Other", "EMAIL:duplicate@example.test")
		self.assertEqual(self.pull()["created"], 0)
		self.assertEqual(self.row().reason, "Possible duplicate")
		self.decide("Ignore")
		self.assertEqual(self.pull()["created"], 0)
		self.assertFalse(policy.pending(self.account))
		self.assertEqual(doc.reload().last_name, "Example")

	def test_permissions(self):
		self.start("TITLE:Original")
		self.edit("Original", "Changed")
		row = self.row()
		user = frappe.session.user
		try:
			frappe.set_user("Guest")
			self.assertRaises(frappe.PermissionError, policy.decide, row.name, "Accept", str(row.modified))
		finally:
			frappe.set_user(user)

	def test_first_address_and_opt_in_title(self):
		frappe.db.set_value(policy.ACCOUNT, self.account, dict(auto_addresses=1, auto_title=1))
		doc = self.start("TITLE:Old")
		self.edit("TITLE:Old", "TITLE:New\r\n" + HOME)
		self.assertEqual(doc.reload().designation, "New")
		self.assertTrue(doc.address)
		self.edit("99 Example", "100 Example")
		self.assertTrue(policy.pending(self.account))
		old = doc.address
		self.decide("Add address")
		self.assertEqual(doc.reload().address, old)
		self.assertEqual(len(policy.active_addresses(doc.name)), 2)

	def test_independent_local_edit(self):
		doc = self.start("EMAIL:before@example.test")
		doc.designation = "Local"
		doc.save()
		self.edit("before@example.test", "after@example.test")
		self.assertEqual(doc.reload().designation, "Local")
		self.assertEqual(doc.email_ids[0].email_id, "after@example.test")
		self.assertEqual(push.push_contact(self.account, doc.name), "updated")
		self.assertIn("TITLE:Local", FakeServer.cards[self.href][1])

	def test_removal_and_repeat(self):
		doc = self.start("EMAIL:first@example.test", "EMAIL:second@example.test")
		self.edit("EMAIL:second@example.test\r\n", "")
		row = self.row()
		self.pull()
		self.assertEqual(self.row().name, row.name)
		self.assertEqual(len(doc.reload().email_ids), 2)
		self.assertRaises(frappe.ValidationError, push.enqueue_contact_push, doc, "on_trash")
		account = frappe.get_doc(policy.ACCOUNT, self.account)
		account.frappe_authoritative = 0
		self.assertRaises(frappe.ValidationError, account.save)

	def test_uid_reuse(self):
		doc = self.start()
		self.edit(doc.carddav_uid, "different", False)
		self.assertEqual(self.pull()["failed"], 1)
		self.assertEqual(self.contact_at(self.href).name, doc.name)

	def test_full_deletion_recheck(self):
		doc = self.start()
		card = FakeServer.cards.pop(self.href)
		FakeServer.full = True
		self.pull()
		self.assertEqual(self.row().reason, "Remote deletion")
		FakeServer.cards[self.href] = card
		self.assertRaises(frappe.ValidationError, self.decide, "Archive")
		self.pull()
		self.assertFalse(doc.reload().archived)
		self.decide("Keep Frappe")

	def test_duplicate_create(self):
		self.start("EMAIL:repeat@example.test")
		href = self.card("Alice", "Different", "EMAIL:repeat@example.test")
		self.pull()
		self.decide("Create separately")
		self.assertEqual(self.contact_at(href).last_name, "Different")

	def test_archive(self):
		doc = self.start()
		del FakeServer.cards[self.href]
		FakeServer.deleted.append(self.href)
		self.pull()
		self.decide("Archive")
		self.assertTrue(doc.reload().archived)

	def test_moved_resource_and_edit(self):
		doc = self.start("TITLE:Old")
		self.edit("TITLE:Old", "TITLE:New", False)
		new = self.href.replace(".vcf", "-moved.vcf")
		FakeServer.cards[new] = FakeServer.cards.pop(self.href)
		FakeServer.deleted = [self.href]
		self.pull()
		self.assertEqual(self.row().resource, new)
		FakeServer.full = True
		self.pull()
		self.decide("Accept")
		self.assertEqual(doc.reload().designation, "New")
		self.assertEqual(doc.carddav_href, new)

	def test_incomplete_fetch_retries(self):
		self.start()
		frappe.db.set_value(policy.ACCOUNT, self.account, "sync_token", "prior")
		with patch.object(FakeServer, "multiget", return_value=[]):
			self.edit("Alice", "Alicia", False)
			self.assertTrue(self.pull()["failed"])
		self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), "prior")

	def test_case_duplicate(self):
		doc = self.start("EMAIL:one@example.test", "EMAIL:two@example.test")
		self.edit("two@example.test", "ONE@example.test")
		self.assertEqual(len(doc.reload().email_ids), 2)
		self.assertTrue(policy.pending(self.account))

	def test_phone_duplicate(self):
		doc = self.start("TEL;TYPE=CELL:+441234567890", "TEL;TYPE=CELL:+441234567891")
		self.edit("+441234567891", "+44 1234 567890")
		self.assertEqual(len(doc.reload().phone_nos), 2)
		self.assertTrue(policy.pending(self.account))

	def test_reappearing_archived_contact(self):
		doc = self.start("TITLE:Old")
		card = FakeServer.cards.pop(self.href)
		FakeServer.deleted = [self.href]
		self.pull()
		self.decide("Archive")
		FakeServer.deleted = []
		FakeServer.cards[self.href] = card
		self.edit("TITLE:Old", "TITLE:New")
		self.assertEqual(self.row().reason, "Inactive contact")
		self.assertRaises(frappe.ValidationError, self.decide, "Accept")
		self.decide("Restore and review")
		self.assertFalse(doc.reload().archived)
		self.assertEqual(push.push_contact(self.account, doc.name), "review")
		self.decide("Accept")
		push.push_contact(self.account, doc.name)
		self.assertIn(self.href, FakeServer.cards)
		self.assertEqual(doc.reload().designation, "New")

	def test_keep_excluded(self):
		doc = self.start("TITLE:Old")
		frappe.db.set_value("Contact", doc.name, "exclude_from_address_book", 1)
		self.edit("TITLE:Old", "TITLE:New")
		self.decide("Keep inactive")
		self.assertFalse(doc.reload().carddav_href)
		self.assertEqual(self.pull()["created"], 0)
		self.assertIn(self.href, FakeServer.cards)

	def test_incomplete_move(self):
		doc = self.start(HOME)
		self.edit("99 Example Road", "")
		self.assertRaises(frappe.ValidationError, self.decide, "Record move")
		self.assertFalse(frappe.db.get_value("Address", doc.address, "disabled"))

	def test_address_version_changed(self):
		doc = self.start(HOME)
		self.edit("99 Example Road", "100 Example Road")
		frappe.db.set_value("Address", doc.address, "address_title", "Locally updated")
		self.assertEqual(self.decide("Record move"), "refresh")
		self.assertFalse(frappe.db.get_value("Address", doc.address, "disabled"))

	def test_retry_skips_held_before_limit(self):
		first = self.start("TITLE:Old")
		self.edit("TITLE:Old", "TITLE:New")
		second = self.contact_at_after_pull(self.card("Other", "Ready"))
		for d in (first, second):
			frappe.db.set_value("Contact", d.name, "carddav_synced_at", None)
		with patch.object(push, "MAX_PENDING_PUSHES", 1):
			self.assertEqual(push.pending_contacts(self.account, self.owner), [second.name])

	def contact_at_after_pull(self, href):
		self.pull()
		return self.contact_at(href)

	def test_user_linked(self):
		doc = self.start("EMAIL:personal@example.test")
		frappe.db.set_value("Contact", doc.name, "user", self.owner)
		self.edit("personal@example.test", "replacement@example.test")
		self.assertTrue(policy.pending(self.account))
		self.assertEqual(doc.reload().email_id, "personal@example.test")

	def test_user_match(self):
		doc = self.start("EMAIL:ordinary@example.test")
		self.edit("ordinary@example.test", self.owner)
		self.assertTrue(policy.pending(self.account))
		self.assertFalse(doc.reload().user)

	def test_photo_hash(self):
		from davsync.carddav import pull, vcard

		card = vcard.Card(photo=b"synthetic")
		self.assertEqual(policy.values(card)["photo"], pull.get_content_hash(card.photo))

	def test_user_comment_email(self):
		self.card("New", "Person", f"EMAIL:{self.owner} (Work)")
		self.assertEqual(self.pull()["created"], 0)
		self.assertEqual(self.row().reason, "Possible duplicate")

	def test_duplicate_candidate_can_retry_if_linked(self):
		doc = self.start("EMAIL:linked@example.test")
		self.card("Other", "Person", "EMAIL:linked@example.test")
		self.pull()
		self.assertEqual(self.row().reason, "Possible duplicate")
		frappe.db.set_value("Contact", doc.name, "carddav_synced_at", None)
		self.assertIn(doc.name, push.pending_contacts(self.account, self.owner))

	def test_archived_disappears_full(self):
		self.check_disappears(True)

	def test_archived_disappears_incremental(self):
		self.check_disappears(False)

	def check_disappears(self, full):
		doc = self.start("TITLE:Old")
		frappe.db.set_value("Contact", doc.name, "archived", 1)
		self.edit("TITLE:Old", "TITLE:New")
		row = self.row()
		del FakeServer.cards[self.href]
		FakeServer.full = full
		FakeServer.deleted = [] if full else [self.href]
		self.pull()
		self.assertEqual(row.reload().status, "Withdrawn")
		self.assertTrue(doc.reload().archived)

	def test_multiple_emails_in_one_value(self):
		doc = self.start("EMAIL:start@example.test")
		self.edit("start@example.test", "a@example.test,b@example.test")
		self.assertTrue(policy.pending(self.account))
		self.assertEqual(doc.reload().email_id, "start@example.test")
		self.assertRaises(frappe.ValidationError, self.decide, "Accept")
		self.decide("Keep Frappe")
