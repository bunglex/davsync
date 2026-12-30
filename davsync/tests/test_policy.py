import json
from unittest.mock import patch

import frappe

from davsync import settings
from davsync.carddav import policy, pull, push
from davsync.carddav.client import CardDAVError
from davsync.tests.test_contacts import ContactSyncCase, FakeServer

HOME = "ADR;TYPE=HOME:;;99 Example Road;Leeds;;LS1 1AA;United Kingdom"


class PolicyCase(ContactSyncCase):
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


class TestPolicy(PolicyCase):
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
		self.assertRaises(frappe.ValidationError, self.decide, "Correct address")
		self.assertEqual(self.decide("Record move"), "Resolved")
		self.assertFalse(address.reload().disabled)
		self.assertEqual(address.address_line1, "99 Example Road")
		self.assertEqual(policy.active_addresses(self.contact_at(other).name), [address.name])
		self.assertEqual(policy.active_addresses(doc.name), [doc.reload().address])
		self.assertTrue(address.has_link("Contact", doc.name))
		self.assertTrue(address.has_link("Contact", self.contact_at(other).name))
		self.assertEqual(push.push_contact(self.account, doc.name), "unchanged")
		self.assertFalse(FakeServer.calls)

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
		self.assertEqual(doc.carddav_account, self.account)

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
		self.assertEqual(doc.reload().carddav_href, self.href)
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


UK = "United Kingdom"
NO_COUNTRY = HOME.removesuffix(UK)
MOVED = NO_COUNTRY.replace("99 Example", "100 Example")


class TestAddressCountries(PolicyCase):
	def setUp(self):
		super().setUp()
		self.config = frappe._dict(default_country="", phone_region="")
		self.enterContext(patch.object(settings, "settings", return_value=self.config))
		self.system_country = UK
		original = frappe.db.get_default

		def get_default(key, *args, **kwargs):
			return self.system_country if key == "country" else original(key, *args, **kwargs)

		self.enterContext(patch.object(frappe.db, "get_default", side_effect=get_default))

	def test_country_resolution(self):
		address = dict(street="1 Example Road", city="Leeds")
		for country in (None, "", "   ", " GB ", UK):
			self.assertEqual(pull.country_for(country), UK)
		self.assertTrue(policy.complete_address(address))
		self.assertEqual(pull.address_fields(address)["country"], UK)
		self.config.default_country = "France"
		self.assertEqual(pull.country_for(""), "France")
		self.assertEqual(pull.country_for("Deutschland"), "Germany")
		self.assertEqual(pull.country_for("gb"), UK)
		self.assertIsNone(pull.country_for("Atlantis"))
		self.assertFalse(policy.complete_address(dict(address, country="Atlantis")))
		self.config.default_country = "Atlantis"
		self.assertIsNone(pull.country_for(""))
		self.config.default_country = self.system_country = None
		self.assertFalse(policy.complete_address(address))
		self.assertEqual(pull.country_for("FR"), "France")

	def test_initial_import_and_outbound(self):
		self.config.default_country = "France"
		self.href = self.card("Alice", "Example", NO_COUNTRY)
		self.assertEqual(self.pull(initial=True)["created"], 1)
		doc = self.contact_at(self.href)
		self.assertEqual(frappe.db.get_value("Address", doc.address, "country"), "France")
		self.assertEqual(push.push_contact(self.account, doc.name), "unchanged")
		frappe.db.set_value("Address", doc.address, "address_line1", "101 Example Road")
		self.assertEqual(push.push_contact(self.account, doc.name), "updated")
		self.assertEqual(self.remote(self.href).addresses[0]["country"], "")
		frappe.db.set_value("Address", doc.address, "country", UK)
		self.assertEqual(push.push_contact(self.account, doc.name), "updated")
		self.assertEqual(self.remote(self.href).addresses[0]["country"], UK)

	def test_explicit_country_and_code_round_trip(self):
		doc = self.start(NO_COUNTRY + "FR")
		self.assertEqual(frappe.db.get_value("Address", doc.address, "country"), "France")
		self.assertEqual(push.push_contact(self.account, doc.name), "unchanged")
		self.edit(";FR", ";")
		self.assertEqual(self.row().reason, "Update")
		self.decide("Correct address")
		self.assertEqual(frappe.db.get_value("Address", doc.address, "country"), UK)

	def test_invalid_import_is_not_defaulted(self):
		# Exercise Document._set_defaults even on a test site without a user default.
		template = frappe.new_doc("Address", as_dict=True)
		template["country"] = UK
		self.enterContext(patch.dict(frappe.local.new_doc_templates, Address=template))
		doc = self.start(NO_COUNTRY + "Atlantis")
		self.assertFalse(frappe.db.get_value("Address", doc.address, "country"))
		self.assertEqual(push.push_contact(self.account, doc.name), "unchanged")
		# A populated local link is indistinguishable from a legacy default.
		# Resolve the unknown country at source before allowing a replacement.
		frappe.db.set_value("Address", doc.address, "country", UK)
		self.assertRaisesRegex(CardDAVError, "country", push.push_contact, self.account, doc.name)
		self.assertEqual(self.remote(self.href).addresses[0]["country"], "Atlantis")
		self.edit("Atlantis", UK)
		self.assertEqual(push.push_contact(self.account, doc.name), "unchanged")
		self.assertFalse(FakeServer.calls)

	def test_invalid_country_blocks_all_address_actions(self):
		doc = self.start(HOME)
		self.edit(HOME, MOVED + "Atlantis")
		for action in ("Record move", "Add address", "Correct address"):
			self.assertRaises(frappe.ValidationError, self.decide, action)
		self.assertEqual(policy.active_addresses(doc.name), [doc.address])
		self.assertEqual(frappe.db.get_value("Address", doc.address, "country"), UK)
		self.assertTrue(policy.pending(self.account))

	def test_omission_and_reappearance_do_not_queue_or_push(self):
		doc = self.start(HOME)
		for old, new in [(HOME, NO_COUNTRY), (NO_COUNTRY, NO_COUNTRY + "GB")]:
			self.edit(old, new)
			self.assertFalse(policy.pending(self.account))
			self.assertEqual(doc.reload().carddav_etag, FakeServer.cards[self.href][0])
			self.assertTrue(doc.carddav_synced_at)
			self.assertEqual(push.push_contact(self.account, doc.name), "unchanged")
		self.assertFalse(FakeServer.calls)

	def test_push_before_pull_of_omission_does_not_overwrite_remote(self):
		doc = self.start(HOME)
		doc.designation = "Local"
		doc.save()
		self.edit(HOME, NO_COUNTRY, False)
		self.assertEqual(push.push_contact(self.account, doc.name), "deferred")
		self.assertFalse(policy.pending(self.account))
		self.assertFalse(FakeServer.calls)
		self.pull()
		self.assertEqual(push.push_contact(self.account, doc.name), "updated")
		self.assertEqual(self.remote(self.href).title, "Local")
		self.assertEqual(self.remote(self.href).addresses[0]["country"], "")

	def test_omission_does_not_hide_conflict(self):
		doc = self.start(HOME)
		frappe.db.set_value("Address", doc.address, "country", "France")
		self.edit(HOME, MOVED)
		self.assertEqual(self.row().reason, "Conflict")
		self.assertEqual(push.push_contact(self.account, doc.name), "review")
		self.assertEqual(frappe.db.get_value("Address", doc.address, "country"), "France")

	def test_missing_country_correction(self):
		doc = self.start(NO_COUNTRY)
		old = doc.address
		self.edit(NO_COUNTRY, MOVED)
		self.assertEqual(self.decide("Correct address"), "Resolved")
		self.assertEqual(doc.reload().address, old)
		address = frappe.get_doc("Address", old)
		self.assertEqual((address.address_line1, address.country), ("100 Example Road", UK))

	def test_legacy_pending_move(self):
		doc = self.start(HOME)
		old = doc.address
		self.edit(HOME, MOVED)
		# Pre-fix reviews stored the country exactly as supplied, including an empty string.
		row = self.row()
		changes = json.loads(row.changes)
		changes["addresses"]["incoming"][0]["country"] = ""
		frappe.db.set_value(policy.REVIEW, row.name, "changes", json.dumps(changes))
		self.assertEqual(self.decide("Record move"), "Resolved")
		self.assertNotEqual(doc.reload().address, old)
		previous = frappe.get_doc("Address", old)
		self.assertTrue(previous.disabled)
		self.assertTrue(previous.has_link("Contact", doc.name))
		self.assertEqual((previous.address_line1, previous.country), ("99 Example Road", UK))
		self.assertEqual(frappe.db.get_value("Address", doc.address, "country"), UK)
		self.assertEqual(push.push_contact(self.account, doc.name), "unchanged")
		self.pull()
		self.assertFalse(policy.pending(self.account))

	def test_missing_country_add_preserves_selection(self):
		doc = self.start(HOME)
		old = doc.address
		self.edit(HOME, MOVED)
		self.assertEqual(self.decide("Add address"), "Resolved")
		self.assertEqual(doc.reload().address, old)
		self.assertEqual(len(policy.active_addresses(doc.name)), 2)
		for name in policy.active_addresses(doc.name):
			self.assertEqual(frappe.db.get_value("Address", name, "country"), UK)

	def test_auto_first_address_needs_valid_default(self):
		frappe.db.set_value(policy.ACCOUNT, self.account, "auto_addresses", 1)
		doc = self.start("TITLE:Original")
		self.edit("TITLE:Original", "TITLE:Original\r\n" + NO_COUNTRY)
		self.assertEqual(frappe.db.get_value("Address", doc.reload().address, "country"), UK)
		self.assertFalse(policy.pending(self.account))

	def test_changed_default_refreshes_pending_move(self):
		doc = self.start(HOME)
		self.edit(HOME, MOVED)
		self.config.default_country = "France"
		self.assertEqual(self.decide("Record move"), "refresh")
		self.assertEqual(policy.active_addresses(doc.name), [doc.address])
		self.assertEqual(json.loads(self.row().changes)["addresses"]["incoming"][0]["country"], "France")

	def test_no_default_cannot_approve_move(self):
		self.system_country = None
		doc = self.start(HOME)
		self.edit(HOME, MOVED)
		self.assertRaises(frappe.ValidationError, self.decide, "Record move")
		self.assertEqual(policy.active_addresses(doc.name), [doc.address])

	def test_push_first_with_extra_remote_edit_still_requires_review(self):
		doc = self.start(HOME)
		doc.designation = "Local"
		doc.save()
		self.edit(HOME, NO_COUNTRY + "\r\nX-EXAMPLE:remote", False)
		self.assertEqual(push.push_contact(self.account, doc.name), "review")
		self.assertEqual(self.row().reason, "Conflict")
		self.assertFalse(FakeServer.calls)

	def test_push_first_unknown_country_is_not_an_omission(self):
		doc = self.start(NO_COUNTRY + "Atlantis")
		doc.designation = "Local"
		doc.save()
		self.edit("Atlantis", "", False)
		self.assertEqual(push.push_contact(self.account, doc.name), "review")
		self.assertIn("addresses", json.loads(self.row().changes))
		self.assertFalse(FakeServer.calls)

	def test_legacy_omission_only_refreshes_instead_of_moving(self):
		doc = self.start(HOME)
		old = doc.address
		# Queue a raw comparison as an older installation would.
		self.system_country = None
		self.edit(HOME, NO_COUNTRY)
		self.system_country = UK
		self.assertEqual(self.decide("Record move"), "refresh")
		self.assertEqual(json.loads(self.row().changes), {})
		self.assertEqual(self.decide("Accept"), "Resolved")
		self.assertEqual(doc.reload().address, old)
		self.assertEqual(policy.active_addresses(doc.name), [old])
		self.assertFalse(policy.pending(self.account))

	def test_mixed_edit_omits_default_without_address_decision(self):
		doc = self.start(HOME, "TITLE:Old")
		self.edit(HOME, NO_COUNTRY, False)
		self.edit("TITLE:Old", "TITLE:New")
		self.assertEqual(set(json.loads(self.row().changes)), {"title"})
		self.assertEqual(self.decide("Accept"), "Resolved")
		self.assertEqual(doc.reload().designation, "New")
		self.assertEqual(policy.active_addresses(doc.name), [doc.address])


class TestDeletionEvidence(PolicyCase):
	def test_locked_href_must_still_match_the_deletion_review(self):
		doc = self.start()
		FakeServer.cards.clear()
		FakeServer.deleted = [self.href]
		self.pull()
		# The listing snapshot can predate the transaction's locking read.
		prior = pull.local_inventory(self.account, FakeServer(self.account).member_key, True)
		frappe.db.set_value("Contact", doc.name, "carddav_href", "moved.vcf", update_modified=False)
		with patch.object(pull, "local_inventory", return_value=prior):
			self.assertRaises(frappe.ValidationError, self.decide, "Archive")
		self.assertEqual(self.row().status, "Pending")
		self.assertFalse(doc.reload().archived)
		self.assertEqual(doc.carddav_href, "moved.vcf")

	def test_unresolved_write_holds_deletion_decisions(self):
		doc = self.start()
		FakeServer.cards.clear()
		FakeServer.deleted = [self.href]
		self.pull()
		push.write_intent.reserve_update(
			self.account, doc.name, doc.carddav_uid, self.href, self.href, doc.carddav_etag, "pending"
		)
		for action in ("Keep locally", "Archive"):
			with self.subTest(action=action):
				self.assertRaises((CardDAVError, frappe.ValidationError), self.decide, action)
				self.assertTrue(push.write_intent.pending_update(doc.name))
				self.assertEqual(self.row().status, "Pending")
				self.assertFalse(doc.reload().archived or doc.exclude_from_address_book)

	def test_ambiguous_pull_does_not_start_outbound_scan(self):
		doc = self.start()
		self.card("Other", "Example", "UID:second")
		frappe.db.set_value(policy.ACCOUNT, self.account, "sync_token", "prior")
		with (
			patch.object(pull, "sync_due", return_value=True),
			patch.object(pull, "is_job_enqueued", return_value=False),
			patch.object(frappe.db, "commit"),
			patch.object(push, "push_pending") as scan,
		):
			pull.pull_all()
		scan.assert_not_called()
		self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), "prior")
		self.assertTrue(frappe.db.get_value(policy.ACCOUNT, self.account, "last_error"))
		self.assertEqual(doc.reload().carddav_href, self.href)

	def test_review_disagrees_with_link_holds_checkpoint(self):
		doc = self.start(HOME)
		self.edit("99 Example", "100 Example")
		row = self.row()
		frappe.db.set_value(policy.ACCOUNT, self.account, "sync_token", "prior")
		FakeServer.cards.clear()
		FakeServer.deleted = [self.href]
		for wrong in ({"resource": "other.vcf"}, {"contact_name": ""}):
			with self.subTest(wrong=wrong):
				frappe.db.set_value(policy.REVIEW, row.name,
					{"resource": self.href, "contact_name": doc.name, **wrong})
				self.assertRaises(CardDAVError, self.pull)
				self.assertEqual(row.reload().status, "Pending")
				self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), "prior")
		self.assertFalse(doc.reload().archived)

	def test_deletion_does_not_accept_another_recycled_path(self):
		doc = self.start()
		href = self.card("Other", "Example")
		self.pull()
		other = self.contact_at(href)
		del FakeServer.cards[self.href]
		FakeServer.deleted = [self.href]
		self.pull()
		etag, raw = FakeServer.cards[href]
		FakeServer.cards[href] = etag, raw.replace(other.carddav_uid, "replacement")
		for action in ("Keep locally", "Archive"):
			with self.subTest(action=action):
				self.assertRaises(CardDAVError, self.decide, action)
				self.assertEqual(self.row().status, "Pending")
				self.assertFalse(doc.reload().archived or doc.exclude_from_address_book)

	def test_persist_review_before_token_and_retry_once(self):
		self.start()
		frappe.db.set_value(policy.ACCOUNT, self.account, "sync_token", "prior")
		FakeServer.cards.clear()
		FakeServer.deleted = [self.href.rsplit("/", 1)[1]]
		with patch.object(policy, "queue", side_effect=RuntimeError("review save failed")):
			self.assertRaises(RuntimeError, self.pull)
		self.assertFalse(policy.pending(self.account))
		self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), "prior")
		self.pull()
		self.pull()
		self.assertEqual(frappe.db.count(policy.REVIEW, {"account": self.account, "status": "Pending"}), 1)
		self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), "token-next")

	def test_incremental_aliases_queue_once_before_checkpoint(self):
		from davsync.carddav.client import CardDAVClient
		from davsync.tests.test_carddav_client import gone, multistatus
		from davsync.tests.test_contacts import BOOK, BOOK_PATH

		doc = self.start()
		key = self.href.removeprefix(BOOK_PATH)
		client = CardDAVClient(self.account)
		for index, href in enumerate((key, BOOK + key, self.href.replace(".vcf", "%2Evcf"))):
			token = f"next-{index}"
			with self.subTest(href=href), patch.object(pull, "CardDAVClient", return_value=client), patch.object(
				client, "request", return_value=multistatus(gone(href), token=token)
			):
				self.pull()
				self.assertEqual(frappe.db.count(policy.REVIEW, {"account": self.account, "status": "Pending"}), 1)
				row = self.row()
				self.assertEqual((row.reason, row.contact_name, row.remote_uid), ("Remote deletion", doc.name, doc.carddav_uid))
				self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), token)
				self.assertFalse(doc.reload().archived)

	def test_unchanged_full_alias_is_not_a_deletion(self):
		doc = self.start()
		FakeServer.full = True
		alias = self.href.replace(".vcf", "%2Evcf")
		FakeServer.cards[alias] = FakeServer.cards.pop(self.href)
		with patch.object(FakeServer, "multiget", side_effect=AssertionError("unchanged")):
			self.assertEqual(self.pull()["skipped"], 1)
		self.assertFalse(policy.pending(self.account))
		self.assertEqual(doc.reload().carddav_href, self.href)

	def test_review_alias_withdrawn_on_deletion(self):
		self.start("EMAIL:duplicate@example.test")
		href = self.card("Other", "Person", "EMAIL:duplicate@example.test")
		self.pull()
		row = self.row()
		self.assertEqual(row.reason, "Possible duplicate")
		del FakeServer.cards[href]
		FakeServer.deleted = [href.rsplit("/", 1)[1]]
		self.pull()
		self.assertEqual(row.reload().status, "Withdrawn")

	def test_local_path_collision_holds_checkpoint(self):
		doc = self.start()
		href = self.card("Other", "Example")
		self.pull()
		second = self.contact_at(href)
		frappe.db.set_value("Contact", second.name, "carddav_href", self.href.replace(".vcf", "%2Evcf"))
		frappe.db.set_value(policy.ACCOUNT, self.account, "sync_token", "prior")
		FakeServer.cards.clear()
		FakeServer.deleted = [self.href]
		self.assertRaises(CardDAVError, self.pull)
		self.assertFalse(policy.pending(self.account))
		self.assertFalse(doc.reload().archived)
		self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), "prior")

	def test_deletion_decisions_need_complete_unique_identity_evidence(self):
		from davsync.tests.test_contacts import vcf

		doc = self.start()
		FakeServer.cards.clear()
		FakeServer.deleted = [self.href]
		self.pull()
		before = tuple(doc.get(k) for k in push.UNLINK_FIELDS)
		raw = vcf("another", "Different", "Person")
		one = ("a.vcf", '"a"', raw)
		alias = self.href.replace(".vcf", "%2Evcf")
		cases = [
			[("a.vcf", '"a"', raw.replace("UID:another\r\n", ""))],
			[("a.vcf", '"a"', raw.replace("UID:", f"UID:{doc.carddav_uid}\r\nUID:"))],
			[one, ("b.vcf", '"b"', raw)],
			[one, ("%61.vcf", '"b"', raw.replace("another", "second"))],
			[(alias, '"a"', raw)],
			[("a.vcf", '"changed"', raw)],
			[one, one],
		]
		for action in ("Archive", "Keep locally"):
			for i, cards in enumerate(cases):
				listed = [(h, t) for h, t, _ in cards]
				if i >= 5:
					listed = [one[:2]]
				with self.subTest(action=action, case=i), patch.object(
					FakeServer, "list_all", return_value=(listed, [], "new", True)
				), patch.object(FakeServer, "multiget", return_value=cards):
					self.assertRaises((frappe.ValidationError, CardDAVError), self.decide, action)
					self.assertEqual(self.row().status, "Pending")
					self.assertFalse(doc.reload().archived or doc.exclude_from_address_book)
					self.assertEqual(tuple(doc.get(k) for k in push.UNLINK_FIELDS), before)

	def test_ambiguous_download_blocks_deletion_review_and_token(self):
		doc = self.start()
		FakeServer.cards.clear()
		FakeServer.deleted = [self.href]
		self.card("Unrelated", "Example", "UID:second")
		frappe.db.set_value(policy.ACCOUNT, self.account, "sync_token", "prior")
		self.assertTrue(self.pull()["failed"])
		self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), "prior")
		self.assertFalse(policy.pending(self.account))
		self.assertFalse(doc.reload().archived)

	def relocated(self):
		doc = self.start("TITLE:Old")
		_, text = FakeServer.cards.pop(self.href)
		FakeServer.deleted = [self.href]
		with patch.object(FakeServer, "sync", return_value=([], [self.href], "T1", False)):
			self.assertFalse(self.pull()["failed"])
		row = self.row()
		self.assertEqual(row.reason, "Remote deletion")
		self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), "T1")
		FakeServer.deleted = []
		FakeServer.cards["new.vcf"] = ('"new"', text.replace("TITLE:Old", "TITLE:New"))
		return doc, row

	def test_later_move_resumes_scheduled_sync_without_a_second_deletion(self):
		doc, row = self.relocated()
		for action in ("Archive", "Keep locally"):
			self.assertRaises(frappe.ValidationError, self.decide, action)
		with (
			patch.object(pull, "sync_due", return_value=True),
			patch.object(pull, "is_job_enqueued", return_value=False),
			patch.object(frappe.db, "commit"),
			patch.object(push, "push_pending") as scan,
			patch.object(FakeServer, "list_all", wraps=FakeServer(self.account).list_all) as inventory,
		):
			pull.pull_all()
			scan.assert_called_once_with(self.account)
			inventory.assert_called_once_with()
		self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), "token-next")
		self.assertEqual((row.reload().resource, row.reason, row.status), ("new.vcf", "Update", "Pending"))
		self.assertEqual(doc.reload().carddav_href, "new.vcf")
		self.assertEqual(doc.designation, "Old")
		self.assertFalse(self.pull()["failed"])
		self.assertEqual(frappe.db.count(policy.REVIEW, {"account": self.account}), 1)
		self.assertFalse(FakeServer.calls)
		self.assertEqual(self.decide("Accept"), "Resolved")
		self.assertEqual(doc.reload().designation, "New")

	def test_later_move_requires_consistent_complete_evidence(self):
		doc, row = self.relocated()
		incoming = ("new.vcf", '"new"')
		for listing in (([incoming], [], "other", False), ([], [], "", True),
				([incoming, (self.href, '"old"')], [], "", True), ([("new.vcf", '"other"')], [], "", True),
				([incoming, ("duplicate.vcf", '"new"')], [], "", True)):
			with self.subTest(listing=listing), patch.object(
				FakeServer, "sync", return_value=([incoming], [], "T2", False)
			), patch.object(FakeServer, "list_all", return_value=listing):
				FakeServer.cards["duplicate.vcf"] = FakeServer.cards["new.vcf"]
				self.assertTrue(self.pull()["failed"])
				self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), "T1")
				self.assertEqual(row.reload().reason, "Remote deletion")
				self.assertEqual(doc.reload().carddav_href, self.href)
		self.assertFalse(FakeServer.calls)

	def test_later_move_holds_stale_local_snapshot(self):
		doc, row = self.relocated()
		frappe.db.set_value("Contact", doc.name, "designation", "Local")
		self.assertTrue(self.pull()["failed"])
		self.assertEqual(row.reload().reason, "Remote deletion")
		self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), "T1")

	def test_later_move_checks_deletion_details_even_without_a_modified_change(self):
		doc, row = self.relocated()
		modified = row.modified
		frappe.db.set_value(policy.REVIEW, row.name, "changes", "{}", update_modified=False)
		self.assertTrue(self.pull()["failed"])
		self.assertEqual(row.reload().modified, modified)
		self.assertEqual((row.reason, row.changes), ("Remote deletion", "{}"))
		self.assertEqual(doc.reload().carddav_href, self.href)
		self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), "T1")

	def test_later_moves_share_one_read_only_inventory_and_keep_the_delta_token(self):
		first = self.card("First", "Example")
		second = self.card("Second", "Example")
		self.assertEqual(self.pull()["created"], 2)
		contacts = [self.contact_at(path) for path in (first, second)]
		cards = FakeServer.cards
		FakeServer.cards = {}
		FakeServer.deleted = [first, second]
		self.assertFalse(self.pull()["failed"])
		FakeServer.deleted = []
		FakeServer.cards = {"a.vcf": cards[first], "b.vcf": cards[second]}
		changed = [(path, tag) for path, (tag, _) in FakeServer.cards.items()]
		with patch.object(FakeServer, "list_all", return_value=(changed, [], "inventory", True)) as inventory:
			self.assertFalse(self.pull()["failed"])
			inventory.assert_called_once_with()
		self.assertEqual([doc.reload().carddav_href for doc in contacts], ["a.vcf", "b.vcf"])
		self.assertEqual(frappe.db.count(policy.REVIEW, dict(account=self.account, reason="Update")), 2)
		self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), "token-next")
		self.assertFalse(FakeServer.calls)

	def test_member_only_full_pull_cannot_infer_a_deletion(self):
		self.invalid_full_pull(complete=False)

	def test_partial_http_holds_full_pull(self):
		self.invalid_full_pull(partial=True)

	def test_partial_http_holds_archive(self):
		self.incomplete_deletion("Archive", "KIND:group", partial=True)

	def test_partial_http_holds_keep_locally(self):
		self.incomplete_deletion("Keep locally", "KIND:group", partial=True)

	def test_partial_http_holds_delayed_move(self):
		self.check_delayed_move(partial=True)

	def test_calendar_full_pull_cannot_infer_a_deletion(self):
		self.invalid_full_pull(calendar=True)

	def invalid_full_pull(self, **listing):
		from davsync.carddav.client import CardDAVClient

		doc = self.start()
		FakeServer.cards.clear()
		self.card("Unrelated", "Team", "KIND:group")
		before = frappe.db.get_value(policy.ACCOUNT, self.account, ["sync_token", "last_sync"])
		with patch.object(FakeServer, "sync", CardDAVClient.sync), FakeServer.http_listing(**listing):
			self.assertRaises(CardDAVError, self.pull, True)
		self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, ["sync_token", "last_sync"]), before)
		self.assertFalse(policy.pending(self.account))
		self.assertEqual(doc.reload().carddav_href, self.href)
		self.assertFalse(doc.archived or FakeServer.calls)

	def incomplete_deletion(self, action, *extra, **listing):
		doc = self.start()
		FakeServer.cards.clear()
		FakeServer.deleted = [self.href]
		self.pull()
		row = self.row()
		self.card("Unrelated", "Example", *extra)
		token = frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token")
		with FakeServer.http_listing(**listing):
			self.assertRaises(CardDAVError, self.decide, action)
		self.assertEqual(self.row().as_dict(), row.as_dict())
		self.assertEqual(doc.reload().carddav_href, self.href)
		self.assertFalse(doc.archived or doc.exclude_from_address_book)
		self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), token)
		with FakeServer.http_listing(complete=True):
			self.assertEqual(self.decide(action), "Resolved")
		self.assertFalse(FakeServer.calls)

	def test_member_only_group_cannot_authorise_archive(self):
		self.incomplete_deletion("Archive", "KIND:group", complete=False)

	def test_member_only_contact_cannot_authorise_keep_locally(self):
		self.incomplete_deletion("Keep locally", complete=False)

	def test_calendar_cannot_authorise_archive(self):
		self.incomplete_deletion("Archive", "KIND:group", calendar=True)

	def test_calendar_cannot_authorise_keep_locally(self):
		self.incomplete_deletion("Keep locally", calendar=True)

	def test_member_only_inventory_holds_delayed_move_until_complete(self):
		self.check_delayed_move(complete=False)

	def test_calendar_holds_delayed_move_until_complete(self):
		self.check_delayed_move(calendar=True)

	def check_delayed_move(self, **listing):
		doc, row = self.relocated()
		before = doc.as_dict()
		for marker in (push.failed_key(doc.name), push.dirty_key(doc.name)):
			frappe.cache.set_value(marker, 1, expires_in_sec=3600)
			self.addCleanup(frappe.cache.delete_value, marker)
		with FakeServer.http_listing(**listing):
			self.assertTrue(self.pull()["failed"])
		self.assertEqual(self.row().as_dict(), row.as_dict())
		self.assertEqual(doc.reload().as_dict(), before)
		self.assertEqual(doc.carddav_href, self.href)
		for marker in (push.failed_key(doc.name), push.dirty_key(doc.name)):
			self.assertEqual(frappe.cache.get_value(marker), 1)
		self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), "T1")
		with FakeServer.http_listing(complete=True):
			self.assertFalse(self.pull()["failed"])
		self.assertEqual(self.row().name, row.name)
		self.assertEqual(doc.reload().carddav_href, "new.vcf")
		self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), "token-next")
		self.assertFalse(FakeServer.calls)

	def group_decision(self, action):
		doc = self.start()
		FakeServer.cards.clear()
		FakeServer.deleted = [self.href]
		self.pull()
		self.card("Alice", "Example", "KIND:group")
		self.assertEqual(self.decide(action), "Resolved")
		self.assertEqual(bool(doc.reload().archived), action == "Archive")
		self.assertEqual(bool(doc.exclude_from_address_book), action == "Keep locally")
		self.assertFalse(FakeServer.calls)

	def test_unrelated_group_allows_archive(self):
		self.group_decision("Archive")

	def test_unrelated_group_allows_keep_locally(self):
		self.group_decision("Keep locally")

	def test_group_cannot_replace_a_contact_or_reuse_its_uid(self):
		doc = self.start()
		FakeServer.cards.pop(self.href)
		FakeServer.deleted = [self.href]
		self.card("Alice", "Example", "KIND:group", uid=doc.carddav_uid)
		frappe.db.set_value(policy.ACCOUNT, self.account, "sync_token", "T1")
		self.assertTrue(self.pull()["failed"])
		self.assertEqual(doc.reload().carddav_href, self.href)
		self.assertFalse(policy.pending(self.account))
		self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), "T1")

	def test_later_move_checks_the_locked_review_after_inventory(self):
		doc, row = self.relocated()
		inventory = FakeServer(self.account).list_all

		def changed():
			frappe.db.set_value(policy.REVIEW, row.name, "status", "Withdrawn")
			return inventory()

		with patch.object(FakeServer, "list_all", side_effect=changed):
			self.assertTrue(self.pull()["failed"])
		self.assertEqual(row.reload().status, "Withdrawn")
		self.assertEqual(doc.reload().carddav_href, self.href)
		self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), "T1")

	def test_later_move_does_not_consume_an_unresolved_write(self):
		doc, row = self.relocated()
		push.write_intent.reserve_update(
			self.account, doc.name, doc.carddav_uid, self.href, self.href, doc.carddav_etag, "pending"
		)
		self.assertTrue(self.pull()["failed"])
		self.assertTrue(push.write_intent.pending_update(doc.name))
		self.assertEqual(row.reload().reason, "Remote deletion")
		self.assertEqual(doc.reload().carddav_href, self.href)
		self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), "T1")
		self.assertFalse(FakeServer.calls)

	def test_group_identity_and_version_are_required_for_deletion_evidence(self):
		from davsync.tests.test_contacts import vcf

		doc = self.start()
		FakeServer.cards.clear()
		FakeServer.deleted = [self.href]
		self.pull()
		group = vcf("group", "Example", "List", "KIND:group")
		for path, version, body in (
			("group.vcf", '"g"', group.replace("VERSION:3.0", "")),
			("group.vcf", '"g"', group.replace("VERSION:3.0", "VERSION:4.0\r\nVERSION:3.0")),
			("group.vcf", '"g"', group.replace("VERSION:3.0", "VERSION:8.0")),
			("group.vcf", '"g"', group.replace("KIND:group", "KIND:org\r\nKIND:group")),
			("group.vcf", '"g"', group.replace("KIND:group", "KIND:group\r\nKIND:group")),
			("group.vcf", '"g"', group.replace("UID:group", "")),
			("group.vcf", '"g"', group.replace("UID:group", "UID:group\r\nUID:second")),
			("group.vcf", '"g"', group.replace("UID:group", "UID:" + doc.carddav_uid)),
			("group.vcf", "", group),
			("../group.vcf", '"g"', group),
			(self.href, '"g"', group),
		):
			with self.subTest(path=path, version=version):
				FakeServer.cards = {path: (version, body)}
				self.assertRaises((CardDAVError, frappe.ValidationError), self.decide, "Archive")
				self.assertEqual(self.row().status, "Pending")
				self.assertFalse(doc.reload().archived)

	def test_later_move_checks_body_even_with_an_unchanged_validator(self):
		doc, row = self.relocated()
		etag, text = FakeServer.cards["new.vcf"]
		for body in ([], [("new.vcf", etag, text.replace("TITLE:New", "TITLE:Changed"))]):
			with self.subTest(body=bool(body)), patch.object(
				FakeServer, "multiget", side_effect=[[("new.vcf", etag, text)], body]
			):
				self.assertTrue(self.pull()["failed"])
				self.assertEqual(row.reload().reason, "Remote deletion")
				self.assertEqual(doc.reload().carddav_href, self.href)
				self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), "T1")
		self.assertFalse(FakeServer.calls)

	def test_later_move_blocks_recycled_old_path_and_new_review_collision(self):
		from davsync.tests.test_contacts import vcf

		doc, row = self.relocated()
		for path, uid in ((self.href, "different"), ("other.vcf", doc.carddav_uid)):
			with self.subTest(path=path), patch.dict(FakeServer.cards, {
				path: ('"other"', vcf(uid, "Another", "Person"))
			}), patch.object(FakeServer, "sync", return_value=([("new.vcf", '"new"')], [], "T2", False)):
				self.assertTrue(self.pull()["failed"])
				self.assertEqual(doc.reload().carddav_href, self.href)
				self.assertEqual(row.reload().reason, "Remote deletion")
				self.assertEqual(frappe.db.get_value(policy.ACCOUNT, self.account, "sync_token"), "T1")

	def test_group_with_contact_details_is_never_adopted(self):
		from davsync.tests.helpers import make_contact

		person = make_contact("Team", "List", emails=["list@example.test"])
		path = self.card("Team", "List", "KIND:group", "EMAIL:list@example.test")
		tag, text = FakeServer.cards[path]
		FakeServer.cards[path] = (tag, text.replace("VERSION:3.0", "VERSION:4.0"))
		self.assertEqual(self.pull()["skipped"], 1)
		self.assertFalse(person.reload().carddav_uid)
		self.assertFalse(policy.pending(self.account))
		self.assertFalse(frappe.db.exists("Contact", {"carddav_account": self.account}))
