from unittest import TestCase
from unittest.mock import Mock, patch

import frappe

from davsync.carddav import policy, push, vcard
from davsync.carddav.client import (
	CardDAVClient,
	CardDAVError,
	ResourceNotFound,
	TransportError,
	UnsafeURL,
)
from davsync.tests.helpers import make_contact, tag
from davsync.tests.test_contacts import BOOK, BOOK_PATH, FakeServer, vcf
from davsync.tests.test_multi_address import HOME, OTHER, WORK
from davsync.tests.test_policy import PolicyCase

UID = "AaK-B_c="
ETAG = '"Version_A"'
ALIAS = BOOK_PATH + "requested.EML"
CANONICAL = BOOK_PATH + "AaK-B_c%3D.vcf"
RAW = vcf(UID, "Synthetic", "Contact", HOME, WORK)


class TestUpdateTarget(TestCase):
	def setUp(self):
		self.client = CardDAVClient.__new__(CardDAVClient)
		self.client.address_book_url = BOOK
		self.client.read_card = Mock(return_value=(RAW, ETAG))
		self.listed = [(CANONICAL, ETAG)]
		self.client.list_all = Mock(return_value=(self.listed, [], "", True))
		self.client.request = Mock()

	def resolve(self, href=ALIAS):
		return self.client.read_update_target(href, UID, ETAG)

	def test_alias_requires_fresh_get_of_listed_spelling(self):
		self.assertEqual(self.resolve(), (CANONICAL, ETAG, RAW))
		self.assertEqual([c.args[0] for c in self.client.read_card.call_args_list], [ALIAS, CANONICAL])

	def test_stale_link_resolved_read_only(self):
		self.client.read_card.side_effect = [ResourceNotFound(), (RAW, ETAG)]
		self.assertEqual(self.resolve(), (CANONICAL, ETAG, RAW))
		self.client.request.assert_not_called()

	def test_ambiguous_absent_or_contradictory_listing(self):
		for rows in ([], [(ALIAS, '"other"')], [(ALIAS, ETAG)] * 2, [(CANONICAL, ETAG), (BOOK + "x", ETAG)]):
			self.listed[:] = rows
			self.assertRaises(CardDAVError, self.resolve)
		self.client.request.assert_not_called()

	def test_alias_different_case_uid_or_version(self):
		for actual in ((RAW.replace(UID, UID.lower()), ETAG), (RAW, ETAG.lower())):
			self.client.read_card.side_effect = [(RAW, ETAG), actual]
			self.assertRaises(CardDAVError, self.resolve)
		self.client.request.assert_not_called()

	def test_recycled_path_does_not_fall_back(self):
		self.client.read_card.return_value = RAW.replace(UID, UID.lower()), ETAG
		self.assertRaises(CardDAVError, self.resolve)
		self.client.list_all.assert_not_called()

	def test_cross_book_and_fragment(self):
		for href in ("https://elsewhere.test/c.vcf", "/other/c.vcf", ALIAS + "#fragment"):
			self.listed[:] = [(href, ETAG)]
			self.assertRaises(UnsafeURL, self.resolve)
		self.client.request.assert_not_called()

	def test_unlisted_multiget_result_cannot_rebind(self):
		self.client.multiget = Mock(return_value=[(BOOK_PATH + "different.vcf", ETAG, RAW)])
		self.assertRaises(CardDAVError, self.client.reconcile_card, ALIAS)

	def test_invalid_update_precondition_never_becomes_create(self):
		for etag in ("", "*", '"v1", "v2"', 'W/"x"\n'):
			self.assertRaises(CardDAVError, self.client.put_card, CANONICAL, RAW, etag)
		self.client.request.assert_not_called()


class TestUpdateRecovery(PolicyCase):
	def changed(self):
		doc = self.start(HOME, WORK, "X-EXTRA:untouched")
		work = next(a.name for a in policy.address_versions(doc.name) if a.carddav_type == "work")
		frappe.db.set_value("Address", work, "address_line1", "55 Business Road")
		return doc

	def test_canonical_path_before_put(self):
		doc = self.changed()
		original = doc.carddav_etag
		frappe.db.set_value("Contact", doc.name, "carddav_href", ALIAS)
		with patch.object(FakeServer, "read_card", side_effect=self.read_alias):
			self.assertEqual(push.push_contact(self.account, doc.name), "updated")
		self.assertEqual(FakeServer.calls, [("put", self.href, original)])
		self.assertEqual(doc.reload().carddav_href, self.href)

	def read_alias(self, href):
		self.assertIn(href, (ALIAS, self.href))
		etag, raw = FakeServer.cards[self.href]
		return raw, etag

	def test_location_already_linked_to_someone_else(self):
		doc = self.changed()
		other = make_contact(tag())
		frappe.db.set_value("Contact", doc.name, "carddav_href", ALIAS)
		frappe.db.set_value("Contact", other.name, dict(carddav_account=self.account, carddav_href=self.href))
		with patch.object(FakeServer, "read_card", side_effect=self.read_alias):
			self.assertRaises(CardDAVError, push.push_contact, self.account, doc.name)
		self.assertFalse(FakeServer.calls)

	def test_interrupted_local_commit_converges_without_another_put(self):
		doc = self.changed()
		with patch.object(push, "store", side_effect=RuntimeError("rollback")):
			self.assertRaises(RuntimeError, push.push_contact, self.account, doc.name)
		self.assertNotEqual(doc.reload().carddav_etag, FakeServer.cards[self.href][0])
		self.assertEqual(push.push_contact(self.account, doc.name), "updated")
		self.assertEqual(push.push_contact(self.account, doc.name), "unchanged")
		self.assertEqual(len(FakeServer.calls), 1)
		self.assertEqual(doc.reload().carddav_etag, FakeServer.cards[self.href][0])
		self.assertFalse(policy.pending(self.account))

	def test_put_transport_failure_after_save(self):
		doc = self.changed()
		server = FakeServer(self.account)

		def save(href, text, etag):
			server.put(href, text, etag)
			raise TransportError()

		with patch.object(server, "put_card", side_effect=save):
			self.assertEqual(push.push_contact(self.account, doc.name, client=server), "updated")
		self.assertEqual(len(FakeServer.calls), 1)
		self.assertIn("55 Business Road", doc.reload().carddav_raw)

	def test_404_with_concurrent_change_requires_review(self):
		doc = self.changed()
		accepted = doc.carddav_raw, doc.carddav_etag
		server = FakeServer(self.account)

		def save(href, text, etag):
			server.put(href, text.replace("X-EXTRA:untouched", "NOTE:someone else"), etag)
			raise ResourceNotFound()

		with patch.object(server, "put_card", side_effect=save):
			self.assertRaises(CardDAVError, push.push_contact, self.account, doc.name, client=server)
		self.assertEqual((doc.reload().carddav_raw, doc.carddav_etag), accepted)
		self.assertEqual(push.push_contact(self.account, doc.name), "review")
		self.assertEqual(len(FakeServer.calls), 1)
		self.assertEqual(self.row().reason, "Conflict")

	def test_404_missing_or_reassigned_target_is_not_recreated(self):
		doc = self.changed()
		server = FakeServer(self.account)
		with (
			patch.object(server, "put_card", side_effect=ResourceNotFound()) as put,
			patch.object(server, "reconcile_card", side_effect=ResourceNotFound()),
		):
			self.assertRaises(CardDAVError, push.push_contact, self.account, doc.name, client=server)
			put.assert_called_once()
		FakeServer.cards.clear()
		self.assertRaises(CardDAVError, push.push_contact, self.account, doc.name)
		FakeServer.cards[self.href] = doc.carddav_etag, RAW
		self.assertRaises(CardDAVError, push.push_contact, self.account, doc.name)
		self.assertFalse(FakeServer.calls)
		self.assertEqual(doc.reload().carddav_href, self.href)

	def test_same_version_changed_payload_or_duplicated_uid_is_unsafe(self):
		doc = self.changed()
		for replacement in ("NOTE:changed", "UID:wrong\r\nUID:" + doc.carddav_uid):
			FakeServer.cards[self.href] = (
				doc.carddav_etag,
				doc.carddav_raw.replace("X-EXTRA:untouched", replacement),
			)
			self.assertRaises(CardDAVError, push.push_contact, self.account, doc.name)
		self.assertFalse(FakeServer.calls)

	def test_partial_link_is_never_created(self):
		doc = self.changed()
		frappe.db.set_value("Contact", doc.name, "carddav_href", None)
		self.assertRaises(CardDAVError, push.push_contact, self.account, doc.name)
		self.assertFalse(FakeServer.calls)

	def test_success_response_with_missing_address(self):
		self.check_bad_success('"new"', "contents differ")

	def test_success_response_with_changed_version(self):
		self.check_bad_success('"race"', "version changed")

	def check_bad_success(self, reported, reason):
		doc = self.changed()
		original = doc.carddav_etag
		server = FakeServer(self.account)
		data = doc.carddav_raw.replace(WORK, "")
		with (
			patch.object(server, "put_card", return_value=(self.href, reported)) as put,
			patch.object(server, "reconcile_card", return_value=(self.href, '"new"', data)),
		):
			self.assertRaisesRegex(
				CardDAVError, reason, push.push_contact, self.account, doc.name, client=server
			)
			put.assert_called_once()
			self.assertEqual(doc.reload().carddav_etag, original)
			self.assertTrue(push.write_intent.has_unresolved(self.account))

	def test_export_only_current_direct_contact_addresses(self):
		from davsync.carddav import pull

		doc = self.start(HOME, WORK, OTHER)
		before = {a.carddav_type: a.name for a in policy.address_versions(doc.name)}
		other = make_contact(tag(), address=before["other"])
		self.edit(OTHER + "\r\n", "")
		self.decide("Remove address")
		self.assertFalse(frappe.db.get_value("Address", other.address, "disabled"))
		# A generic third party stands in for a custom Site or Project. Sharing a
		# party with the Contact, or a reverse link, cannot establish correspondence.
		fields = pull.address_fields(vcard.parse(RAW).addresses[0])
		fields["address_line1"] = "Private Site Road"
		site = pull.insert_address("User", self.owner, tag(), fields, "other")
		doc.reload()
		doc.append("links", dict(link_doctype="User", link_name=self.owner))
		doc.append("links", dict(link_doctype="Address", link_name=site.name))
		doc.save()
		frappe.db.set_value("Address", before["work"], "address_line1", "55 Business Road")
		self.assertEqual(push.push_contact(self.account, doc.name), "updated")
		self.assertEqual(
			{a["type"]: a["street"] for a in self.remote(self.href).addresses},
			{"home": "30 Test Road", "work": "55 Business Road"},
		)
		self.assertEqual(len(FakeServer.calls), 1)

	def test_orphaned_selection_and_non_correspondence_role_block_put(self):
		doc = self.changed()
		rows = policy.address_versions(doc.name)
		frappe.db.set_value("Contact", doc.name, "address", rows[0].name)
		frappe.db.set_value("Address", rows[0].name, "disabled", 1)
		self.assertRaisesRegex(CardDAVError, "selected address", push.push_contact, self.account, doc.name)
		frappe.db.set_value(
			"Address", rows[0].name, dict(disabled=0, address_type="Billing", carddav_type="")
		)
		self.assertRaisesRegex(CardDAVError, "correspondence", push.push_contact, self.account, doc.name)
		self.assertFalse(FakeServer.calls)

	def test_two_business_locations_cannot_silently_collapse_to_one(self):
		doc = self.changed()
		home = next(a.name for a in policy.address_versions(doc.name) if a.carddav_type == "home")
		frappe.db.set_value("Address", home, "carddav_type", "work")
		self.assertRaisesRegex(CardDAVError, "ambiguous", push.push_contact, self.account, doc.name)
		self.assertFalse(FakeServer.calls)

	def test_uncertain_before_save_survives_next_pass(self):
		doc = self.changed()
		server = FakeServer(self.account)
		with patch.object(server, "put_card", side_effect=TransportError()) as put:
			for _ in range(2):
				self.assertRaises(CardDAVError, push.push_contact, self.account, doc.name, client=server)
			put.assert_called_once()
		self.assertTrue(push.write_intent.has_unresolved(self.account))
		self.assertEqual(push.write_intent.pending_update(doc.name).base_etag, doc.carddav_etag)
		with self.assertRaises(CardDAVError), push.write_intent.account_operation(self.account):
			self.fail("account must remain blocked")
		self.assertFalse(FakeServer.calls)

	def test_late_commit_recovers_even_with_push_off(self):
		doc = self.changed()
		server = FakeServer(self.account)
		with patch.object(server, "put_card", side_effect=TransportError()) as put:
			self.assertRaises(CardDAVError, push.push_contact, self.account, doc.name, client=server)
		# Simulate the original request settling after the first read-back.
		FakeServer.cards[self.href] = FakeServer.new_etag(), put.call_args.args[1]
		frappe.db.set_value(policy.ACCOUNT, self.account, "push_enabled", 0)
		with patch.object(frappe.db, "commit"):
			self.assertEqual(push.reconcile_update(self.account, doc.name), "updated")
		self.assertFalse(push.write_intent.has_unresolved(self.account))
		self.assertEqual(doc.reload().carddav_etag, FakeServer.cards[self.href][0])
		self.assertFalse(FakeServer.calls)

	def test_new_local_edit_does_not_replace_inflight_proposal(self):
		doc = self.changed()
		with patch.object(push, "store", side_effect=RuntimeError("rollback")):
			self.assertRaises(RuntimeError, push.push_contact, self.account, doc.name)
		frappe.db.set_value("Contact", doc.name, "designation", "New edit")
		self.assertRaisesRegex(CardDAVError, "Local proposal", push.push_contact, self.account, doc.name)
		self.assertTrue(push.write_intent.has_unresolved(self.account))
		self.assertEqual(len(FakeServer.calls), 1)

	def test_failed_reservation_blocks_update(self):
		doc = self.changed()
		with patch.object(push.write_intent, "reserve_update", side_effect=RuntimeError()):
			self.assertRaises(RuntimeError, push.push_contact, self.account, doc.name)
		self.assertFalse(FakeServer.calls)

	def test_davmail_photo_guard_precedes_reservation(self):
		doc = self.changed()
		server = FakeServer(self.account)
		server.davmail = True
		self.assertRaisesRegex(
			CardDAVError, "photograph", push.push_contact, self.account, doc.name, client=server
		)
		self.assertFalse(FakeServer.calls)
		self.assertFalse(push.write_intent.has_unresolved(self.account))

	def test_guarded_gateway_blocks_unseen_revision_in_legacy_mode(self):
		doc = self.changed()
		frappe.db.set_value(policy.ACCOUNT, self.account, "frappe_authoritative", 0)
		server = FakeServer(self.account)
		server.davmail = True
		self.edit("X-EXTRA:untouched", "X-EXTRA:concurrent", sync=False)
		self.assertRaisesRegex(
			CardDAVError, "revision", push.push_contact, self.account, doc.name, client=server
		)
		self.assertFalse(FakeServer.calls)

	def test_photo_change_in_readback_holds_even_on_200(self):
		doc = self.changed()
		server = FakeServer(self.account)
		server.davmail = True
		server.guarded_member = server.member(self.href), doc.carddav_etag

		def save(href, text, etag):
			return href, server.put(href, text.replace("X-EXTRA:untouched", "PHOTO;VALUE=uri:test"), etag)

		with patch.object(server, "put_card", side_effect=save):
			self.assertRaisesRegex(
				CardDAVError, "read-back", push.push_contact, self.account, doc.name, client=server
			)
		self.assertTrue(push.write_intent.has_unresolved(self.account))
		self.assertEqual(len(FakeServer.calls), 1)

	def test_uncertain_contact_cannot_be_rebound_or_deleted(self):
		doc = self.changed()
		with patch.object(push, "store", side_effect=RuntimeError("rollback")):
			self.assertRaises(RuntimeError, push.push_contact, self.account, doc.name)
		self.assertRaises(frappe.ValidationError, push.enqueue_contact_push, doc, "on_trash")
		frappe.db.set_value("Contact", doc.name, "carddav_href", ALIAS)
		self.assertRaisesRegex(CardDAVError, "identity", push.push_contact, self.account, doc.name)
		self.assertTrue(push.write_intent.has_unresolved(self.account))
		self.assertEqual(len(FakeServer.calls), 1)

	def test_standard_provider_photo_unchanged(self):
		doc = self.start(HOME, WORK, "item1.PHOTO;VALUE=uri:https://example.invalid/picture")
		frappe.db.set_value("Contact", doc.name, "designation", "Updated")
		self.assertEqual(push.push_contact(self.account, doc.name), "updated")
		self.assertIn("item1.PHOTO;VALUE=uri:https://example.invalid/picture", FakeServer.cards[self.href][1])
		self.assertFalse(push.write_intent.has_unresolved(self.account))

	def test_davmail_blocks_proposed_photo_change(self):
		doc = self.changed()
		server = FakeServer(self.account)
		server.davmail = True
		server.guarded_member = server.member(self.href), doc.carddav_etag
		render = vcard.render

		def edited(*args):
			return render(*args).replace("END:VCARD", "PHOTO;ENCODING=b:YWJj\r\nEND:VCARD")

		with patch.object(vcard, "render", side_effect=edited):
			self.assertRaisesRegex(
				CardDAVError, "photo changes", push.push_contact, self.account, doc.name, client=server
			)
		self.assertFalse(FakeServer.calls)
		self.assertFalse(push.write_intent.has_unresolved(self.account))


class TestCommercialPreference(PolicyCase):
	def test_indirect_billing_does_not_block_a_phone_update(self):
		doc = self.start(HOME)
		billing = frappe.get_doc(doctype="Address", address_type="Billing", address_title=tag(),
			address_line1="1 Commercial Lane", city="Chester", country="United Kingdom").insert()
		doc.address = billing.name
		doc.append("phone_nos", {"phone": "07700 900451", "carddav_type": "cell"})
		doc.save()
		self.assertEqual(push.push_contact(self.account, doc.name), "updated")
		self.assertEqual([row["street"] for row in self.remote(self.href).addresses], ["30 Test Road"])
		self.assertIn(("07700 900451", "cell"), self.remote(self.href).phones)

	def test_direct_work_billing_never_becomes_an_adr(self):
		doc = self.start(HOME)
		billing = frappe.get_doc(doctype="Address", address_type="Billing", carddav_type="WORK",
			address_title=tag(), address_line1="2 Commercial Lane", city="Chester", country="United Kingdom",
			links=[dict(link_doctype="Contact", link_name=doc.name)]).insert()
		doc.designation = "Surveyor"
		doc.save()
		self.assertEqual(push.push_contact(self.account, doc.name), "updated")
		self.assertEqual([row["street"] for row in self.remote(self.href).addresses], ["30 Test Road"])
		self.assertEqual(billing.reload().carddav_type, "WORK")

	def test_accepted_work_converted_to_billing_is_held(self):
		doc = self.start(WORK)
		accepted = doc.carddav_raw
		row = policy.address_versions(doc.name)[0]
		frappe.db.set_value("Address", row.name, {"address_type": "Billing", "carddav_type": "WORK"})
		doc.designation = "Surveyor"
		doc.save()
		self.assertRaisesRegex(CardDAVError, "commercial", push.push_contact, self.account, doc.name)
		self.assertFalse(FakeServer.calls)
		self.assertEqual(doc.reload().carddav_raw, accepted)

	def test_business_pref_and_untyped_roles(self):
		from davsync.carddav import address_review, pull

		for label, slot, native in (("BUSINESS,PREF", "work", "Office"), ("PREF,HOME", "home", "Personal"),
				("PREF", "other", "Other"), ("", "other", "Other"), ("HOME,WORK", None, "Other"),
				("PRIVATE-OFFICE", None, "Other")):
			self.assertEqual(address_review.slot(label), slot)
			self.assertEqual(pull.address_type(label), native)
