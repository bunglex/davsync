"""Real transaction checks. Run last, on a disposable, network-isolated database only."""

import unittest
from unittest.mock import patch

import frappe

from davsync.carddav import push, single, write_intent
from davsync.carddav.client import CardDAVError
from davsync.tests.helpers import make_carddav_account, make_contact, tag
from davsync.tests.test_contacts import BOOK, BOOK_PATH, FakeServer


class TestContactLifecycle(unittest.TestCase):
	def setUp(self):
		if not (frappe.flags.in_test and frappe.flags.davsync_disposable_database
				and frappe.conf.pause_scheduler and frappe.are_emails_muted()):
			self.skipTest("Requires an explicitly disposable database with isolated Redis and no workers")
		self.assertEqual(frappe.session.user, "Administrator")
		self.jobs = self.enterContext(patch.object(frappe, "enqueue"))
		self.enterContext(patch.object(push, "CardDAVClient", FakeServer))
		FakeServer.cards, FakeServer.calls = {}, []
		self.account = self.book()
		self.person = make_contact("Local", tag())
		frappe.db.commit()
		self.jobs.reset_mock()
		self.addCleanup(frappe.db.rollback)

	def book(self, push_enabled=1):
		doc = make_carddav_account(address_book_url=BOOK, enabled=1,
			push_enabled=push_enabled, frappe_authoritative=1)
		doc.db_set("sync_token", tag())
		return doc.name

	def export(self):
		code = single.first_export(self.account, self.person.name).split()[-1]
		single.first_export(self.account, self.person.name, approve=code)
		self.person.reload()

	def test_explicit_first_export_is_bound_to_one_account_and_version(self):
		other, inbound = self.book(), self.book(0)
		name = self.person.name
		frappe.db.commit()
		push.run_push(name)
		for account in (self.account, other, inbound):
			self.assertNotIn(name, push.pending_contacts(account, "Administrator"))
			push.run_push_all(account)
		self.assertFalse(FakeServer.calls)
		self.assertRaises(single.Stop, single.first_export, inbound, name)
		code = single.first_export(self.account, name).split()[-1]
		self.assertRaises(single.Stop, single.first_export, other, name, approve=code)
		self.person.designation = "Updated"
		self.person.save()
		frappe.db.commit()
		self.assertRaises(single.Stop, single.first_export, self.account, name, approve=code)
		self.export()
		self.assertRaises(single.Stop, single.first_export, other, name)
		self.assertEqual(self.person.carddav_account, self.account)
		self.assertEqual(len(FakeServer.calls), 1)

	def test_durable_stop_and_legacy_workers(self):
		self.export()
		doc = self.person
		settings = push.can_push(self.account)
		for _ in range(20):
			push.allow_delete(self.account)
		self.assertRaises(push.MassDeleteBlocked, push.allow_delete, self.account)
		frappe.db.rollback()
		frappe.cache.delete(frappe.cache.make_key(f"carddav-deletes:{self.account}"))
		self.assertRaises(push.MassDeleteBlocked, push.allow_delete, self.account)
		for field in ("archived", "exclude_from_address_book", None):
			if field:
				doc.set(field, 1)
				doc.save()
				frappe.db.commit()
				push.run_push(doc.name)
				doc.set(field, 0)
			else:
				self.assertRaises(frappe.ValidationError, frappe.delete_doc, "Contact", doc.name)
				frappe.db.rollback()
				push.run_delete(doc.name, self.account, doc.carddav_href, doc.carddav_etag)
			self.assertEqual(push.push_contact(self.account, doc.name, settings), "skipped")
			with write_intent.independent_database() as db:
				self.assertEqual(db.sql("SELECT push_enabled FROM `tabCardDAV Account` WHERE name=%s",
					(self.account,))[0][0], 0)
		self.assertEqual(len(FakeServer.calls), 1)

	def test_former_owner_commits_once_and_rollback_is_silent(self):
		self.export()
		mover = self.person
		self.person = make_contact("Remaining", tag())
		frappe.db.commit()
		self.export()
		resident = self.person
		address = frappe.get_doc(doctype="Address", address_title=tag(), address_type="Personal",
			address_line1="10 Shared Lane", city="Chester", country="United Kingdom",
			links=[dict(link_doctype="Contact", link_name=p.name) for p in (mover, resident)]).insert()
		frappe.db.commit()
		self.assertEqual({c.kwargs["contact"] for c in self.jobs.call_args_list}, {mover.name, resident.name})
		for doc in (mover, resident):
			push.run_push(doc.name)
		self.jobs.reset_mock()
		for commit in (False, True):
			address.reload()
			address.remove(next(r for r in address.links if r.link_name == mover.name))
			address.save()
			push.on_address_update(address)
			self.jobs.assert_not_called()
			if not commit:
				frappe.db.rollback()
			else:
				frappe.db.commit()
		self.jobs.assert_called_once()
		self.assertEqual(self.jobs.call_args.kwargs["contact"], mover.name)
		before = len(FakeServer.calls)
		push.run_push(mover.name)
		push.run_push(mover.name)
		self.assertEqual(len(FakeServer.calls), before + 1)
		self.assertFalse(push.vcard.parse(mover.reload().carddav_raw).addresses)
		self.assertTrue(push.vcard.parse(resident.reload().carddav_raw).addresses)

	def test_remote_success_survives_local_rollback(self):
		self.export()
		doc = self.person
		doc.designation = "Architect"
		doc.save()
		frappe.db.commit()
		with patch.object(push, "store", side_effect=RuntimeError("local failure")):
			self.assertRaises(RuntimeError, push.push_contact, self.account, doc.name)
		frappe.db.rollback()
		self.assertTrue(write_intent.pending_update(doc.name))
		self.assertRaises(CardDAVError, push.run_push_all, self.account)
		self.assertEqual(push.reconcile_update(self.account, doc.name), "updated")
		self.assertFalse(write_intent.pending_update(doc.name))
		self.assertEqual(len(FakeServer.calls), 2)

	def test_restore_bulk_and_old_jobs_keep_one_identity(self):
		from frappe.desk.doctype.bulk_update.bulk_update import submit_cancel_or_update_docs

		self.export()
		doc = self.person
		original = tuple(doc.get(k) for k in push.UNLINK_FIELDS)
		for key in ("archived", "exclude_from_address_book"):
			self.assertFalse(submit_cancel_or_update_docs("Contact", [doc.name], "update", {key: 1}))
			push.run_push(doc.name)
			push.run_delete(doc.name, self.account, doc.carddav_href, doc.carddav_etag)
			doc.reload()
			self.assertTrue(doc.get(key))
			self.assertEqual(tuple(doc.get(k) for k in push.UNLINK_FIELDS), original)
			doc.set(key, 0)
			doc.save()
			frappe.db.commit()
		frappe.db.set_value("Contact", doc.name, "owner", "Guest")
		frappe.db.commit()
		push.run_push(doc.name)
		self.assertEqual(tuple(doc.reload().get(k) for k in push.UNLINK_FIELDS), original)
		frappe.db.set_value("Contact", doc.name, "owner", "Administrator")
		frappe.db.commit()
		doc.reload().designation = "Restored"
		doc.save()
		frappe.db.commit()
		push.run_push(doc.name)
		self.assertEqual(len(FakeServer.calls), 2)
		self.assertEqual(doc.reload().carddav_uid, original[-1])

	def test_replacement_across_two_saves_and_savepoint_rollback(self):
		self.export()
		doc = self.person
		def address(street):
			return frappe.get_doc(doctype="Address", address_title=tag(), address_type="Personal",
				address_line1=street, city="Chester", country="United Kingdom",
				links=[dict(link_doctype="Contact", link_name=doc.name)]).insert()
		old = address("1 Cedar Lane")
		frappe.db.commit()
		push.run_push(doc.name)
		self.jobs.reset_mock()
		frappe.db.savepoint("hold")
		old.set("links", [])
		old.save()
		frappe.db.rollback(save_point="hold")
		frappe.db.commit()
		self.jobs.assert_not_called()
		old.reload().set("links", [])
		old.save()
		old.address_title = tag()
		old.save()
		address("2 Cedar Lane")
		frappe.db.commit()
		self.jobs.assert_called_once()
		push.run_push(doc.name)
		self.assertEqual([a["street"] for a in push.vcard.parse(doc.reload().carddav_raw).addresses], ["2 Cedar Lane"])

	def test_duplicate_and_uncertain_create_cannot_be_replayed(self):
		name = self.person.name
		card = push.card_from_contact(self.person)
		card.uid = tag()
		FakeServer.cards[BOOK_PATH + "other.vcf"] = ('"other"', push.vcard.render(card, ""))
		self.assertRaisesRegex(single.Stop, "duplicate", single.first_export, self.account, name)
		FakeServer.cards.clear()
		code = single.first_export(self.account, name).split()[-1]
		with patch.object(push, "store", side_effect=RuntimeError("local failure")):
			self.assertRaises(RuntimeError, single.first_export, self.account, name, approve=code)
		frappe.db.rollback()
		self.assertTrue(write_intent.has_unresolved(self.account))
		self.assertRaises(CardDAVError, single.first_export, self.account, name, approve=code)
		push.run_push(name)
		self.assertEqual(len(FakeServer.calls), 1)
		self.assertFalse(self.person.reload().carddav_href)

	def test_address_retry_survives_lost_job(self):
		self.export()
		doc = self.person
		modified = doc.modified
		address = frappe.get_doc(doctype="Address", address_title=tag(), address_type="Personal",
			address_line1="17 New Road", city="Chester", country="United Kingdom",
			links=[dict(link_doctype="Contact", link_name=doc.name)]).insert()
		frappe.db.commit()
		push.run_push(doc.name)
		before = len(FakeServer.calls)
		address.address_line1 = "18 New Road"
		address.save()
		frappe.db.commit()
		with patch.object(FakeServer, "read_update_target", side_effect=TimeoutError):
			push.run_push(doc.name)
		frappe.db.commit()  # End the failed worker transaction before the scheduled retry.
		self.assertNotIn(doc.name, push.pending_contacts(self.account, "Administrator"))
		for key in (push.failed_key, push.dirty_key):
			frappe.cache.delete_value(key(doc.name))
		self.assertEqual(doc.reload().modified, modified)
		self.assertIn(doc.name, push.pending_contacts(self.account, "Administrator"))
		push.push_pending(self.account)
		push.push_pending(self.account)
		self.assertEqual(len(FakeServer.calls), before + 1)
		self.assertIn("18 New Road", doc.reload().carddav_raw)

	def test_existing_location_or_uid_cannot_be_adopted(self):
		from davsync.tests.test_contacts import vcf

		existing = BOOK_PATH + "unrelated.vcf"
		FakeServer.cards[existing] = ('"old"', vcf("other", "Another", "Person"))
		with patch.object(FakeServer, "put_card", return_value=(existing, '"old"')):
			self.assertRaises(CardDAVError, self.export)
		self.assertTrue(write_intent.has_unresolved(self.account))
		self.assertFalse(self.person.reload().carddav_href)

	def test_mismatched_validator(self):
		def put(server, href, text, etag):
			server.put(href, text, etag)
			return href, '"wrong"'

		with patch.object(FakeServer, "put_card", put):
			self.assertRaises(CardDAVError, self.export)
		self.assertTrue(write_intent.has_unresolved(self.account))

	def test_wrong_content_at_new_location(self):
		def put(server, href, text, etag):
			return href, server.put(href, text.replace("Local", "Stranger"), etag)

		with patch.object(FakeServer, "put_card", put):
			self.assertRaises(CardDAVError, self.export)
		self.assertTrue(write_intent.has_unresolved(self.account))

	def test_server_assigns_identity(self):
		def put(server, href, text, etag):
			target = BOOK_PATH + "assigned.vcf"
			text = text.replace(push.vcard.parse(text).uid, "assigned").replace("\r\n", "\n")
			return target, server.put(target, text, etag)

		with patch.object(FakeServer, "put_card", put):
			self.export()
		self.assertEqual(self.person.carddav_uid, "assigned")

	def test_existing_uid_at_fresh_location(self):
		from davsync.tests.test_contacts import vcf

		FakeServer.cards[BOOK_PATH + "other.vcf"] = ('"old"', vcf("other", "Another", "Person"))

		def put(server, href, text, etag):
			return href, server.put(href, text.replace(push.vcard.parse(text).uid, "other"), etag)

		with patch.object(FakeServer, "put_card", put):
			self.assertRaises(CardDAVError, self.export)
		self.assertTrue(write_intent.has_unresolved(self.account))

	def test_first_export_commit_failure(self):
		commit = frappe.db.commit

		def fail_after_put():
			if FakeServer.calls:
				raise RuntimeError("commit unavailable")
			commit()

		with patch.object(frappe.db, "commit", fail_after_put):
			self.assertRaises(RuntimeError, self.export)
		self.assertTrue(write_intent.has_unresolved(self.account))
		self.assertFalse(self.person.reload().carddav_href)
		self.assertRaises(CardDAVError, self.export)
		self.assertEqual(len(FakeServer.calls), 1)

	def test_first_export_timeout(self):
		def timeout(server, href, text, etag):
			server.put(href, text, etag)
			raise TimeoutError

		with patch.object(FakeServer, "put_card", timeout):
			self.assertRaises(TimeoutError, self.export)
		self.assertTrue(write_intent.has_unresolved(self.account))
		self.assertRaises(CardDAVError, self.export)
		self.assertEqual(len(FakeServer.calls), 1)

	def test_inventory_is_part_of_approval_even_if_provider_reuses_etag(self):
		from davsync.tests.test_contacts import vcf

		path = BOOK_PATH + "other.vcf"
		FakeServer.cards[path] = ('"same"', vcf("other", "Other", "Person"))
		code = single.first_export(self.account, self.person.name).split()[-1]
		FakeServer.cards[path] = ('"same"', vcf("other", "Changed", "Person"))
		self.assertRaises(single.Stop, single.first_export, self.account, self.person.name, approve=code)
		self.assertFalse(FakeServer.calls)

	def test_first_export_requires_collection_at_preview_and_approval(self):
		from davsync.tests.test_contacts import vcf

		for kind in ("group", "individual"):
			FakeServer.cards["other.vcf"] = ('"v"', vcf("other", "Other", "Person", f"KIND:{kind}"))
			args = self.account, self.person.name
			code = single.first_export(*args).split()[-1]
			with FakeServer.http_listing(complete=False):
				self.assertRaises(CardDAVError, single.first_export, *args)
				self.assertRaises(CardDAVError, single.first_export, *args, approve=code)
			self.assertFalse(FakeServer.calls)
			self.assertFalse(write_intent.has_unresolved(self.account))
			self.assertFalse(self.person.reload().carddav_href)
		with FakeServer.http_listing(complete=True):
			self.export()
		self.assertEqual(len(FakeServer.calls), 1)
		self.assertTrue(self.person.carddav_href)

	def test_calendar_blocks_first_export_until_valid_approval(self):
		self.check_invalid_before_put(calendar=True)

	def test_partial_http_holds_first_export(self):
		self.check_invalid_before_put(partial=True)

	def test_partial_http_after_put_holds_first_export(self):
		self.check_invalid_after_put(partial=True)

	def check_invalid_before_put(self, **invalid):
		from davsync.tests.test_contacts import vcf

		FakeServer.cards["team.vcf"] = ('"v"', vcf("other", "Other", "Person", "KIND:group"))
		args = self.account, self.person.name
		with self.subTest(step="preview"), FakeServer.http_listing(**invalid):
			self.assertRaises(CardDAVError, single.first_export, *args)
		self.assertFalse(FakeServer.calls)
		with FakeServer.http_listing():
			code = single.first_export(*args).split()[-1]
		with FakeServer.http_listing(**invalid):
			self.assertRaises(CardDAVError, single.first_export, *args, approve=code)
		self.assertFalse(FakeServer.calls)
		self.assertFalse(write_intent.has_unresolved(self.account))
		self.assertFalse(self.person.reload().carddav_href or self.person.carddav_uid or self.person.carddav_account)
		with FakeServer.http_listing():
			self.export()
		self.assertEqual(len(FakeServer.calls), 1)
		self.assertTrue(self.person.carddav_href)

	def test_missing_collection_after_put_holds_first_export(self):
		self.check_invalid_after_put(complete=False)

	def test_calendar_after_put_holds_first_export(self):
		self.check_invalid_after_put(calendar=True)

	def check_invalid_after_put(self, **invalid):
		def listing(client):
			return client.propfind_listing(**invalid) if FakeServer.calls else client.propfind_listing()

		with patch.object(FakeServer, "list_all", listing):
			self.assertRaises(CardDAVError, self.export)
		frappe.db.rollback()
		self.assertTrue(write_intent.has_unresolved(self.account))
		self.assertFalse(self.person.reload().carddav_href or self.person.carddav_uid or self.person.carddav_account)
		self.assertEqual(frappe.db.get_value(write_intent.DOCTYPE, write_intent.intent_name(self.person.name),
			"status"), "Uncertain")
		self.assertRaises(CardDAVError, self.export)
		self.assertEqual(len(FakeServer.calls), 1)

	def test_first_export_rejects_partial_book(self):
		from davsync.tests.test_carddav_client import entry, multistatus
		from davsync.carddav.client import CardDAVClient

		client = CardDAVClient(self.account)
		partial = multistatus(entry(BOOK_PATH, "<d:resourcetype><d:collection/></d:resourcetype>"),
			entry(BOOK_PATH + "restricted.vcf", "", "403 Denied"))
		with patch.object(push, "CardDAVClient", return_value=client), patch.object(
				client, "request", return_value=partial), patch.object(client, "put_card") as put:
			self.assertRaises(CardDAVError, self.export)
			put.assert_not_called()
		self.assertFalse(write_intent.has_unresolved(self.account))

	def test_canonical_alias_linked_to_another_contact(self):
		another = make_contact("Elsewhere", tag())
		frappe.db.set_value("Contact", another.name, {
			"carddav_account": self.account, "carddav_href": BOOK + "%61ssigned.vcf", "carddav_uid": tag(),
		})
		frappe.db.commit()

		def put(server, href, text, etag):
			target = BOOK_PATH + "assigned.vcf"
			return target, server.put(target, text, etag)

		with patch.object(FakeServer, "put_card", put):
			self.assertRaises(CardDAVError, self.export)
		self.assertTrue(write_intent.has_unresolved(self.account))
		self.assertFalse(self.person.reload().carddav_href)

	def test_repeated_name_cannot_hide_an_unrelated_card(self):
		def put(server, href, text, etag):
			text = text.replace("BEGIN:VCARD", "BEGIN:VCARD\r\nFN:Another Person")
			return href, server.put(href, text, etag)

		with patch.object(FakeServer, "put_card", put):
			self.assertRaises(CardDAVError, self.export)
		self.assertTrue(write_intent.has_unresolved(self.account))

	def test_first_export_rejects_unapproved_structured_content(self):
		def put(server, href, text, etag):
			# A different additional name is invisible to the Contact field mapping.
			changed = text.replace(";Local;", ";Local;Another")
			self.assertNotEqual(text, changed)
			return href, server.put(href, changed, etag)

		with patch.object(FakeServer, "put_card", put):
			self.assertRaises(CardDAVError, self.export)
		self.assertFalse(self.person.reload().carddav_href)
		self.assertTrue(write_intent.has_unresolved(self.account))

	def test_creation_comparison_preserves_unit_and_allows_formatting(self):
		raw = ("BEGIN:VCARD\nVERSION:3.0\nUID:original\nN:Test;Local;;;\nFN:Local Test\n"
			"TEL;TYPE=WORK:+44 20 7946 0123\nADR;TYPE=HOME:;;2 Test Road;Chester;;CH1 1AA;GB\nEND:VCARD")
		expected = push.creation_values(raw)
		normal = raw.replace("original", "assigned").replace("+44 20 7946 0123", "tel:+442079460123")
		self.assertEqual(expected, push.creation_values(normal.replace("\n", "\r\n")))
		self.assertNotEqual(expected, push.creation_values(raw.replace(";;2 Test Road", ";Unit B;2 Test Road")))

	def alias_export(self, *, change_alias=False, change_listed=False, duplicate=None):
		from davsync.carddav.client import CardDAVClient

		client = CardDAVClient(self.account)
		alias, canonical = BOOK + "provider.EML", BOOK_PATH + "assigned.vcf"
		cards = {}
		self.person.append("phone_nos", {"phone": "+442079460123", "is_primary_phone": 1})
		self.person.save()
		frappe.db.commit()

		def put(path, raw, validator):
			self.assertIsNone(validator)
			FakeServer.calls.append(path)
			raw = raw.replace(push.vcard.parse(raw).uid, "provider-id")
			formatted = raw.replace("+442079460123", "+44 20 7946 0123")
			self.assertNotEqual(raw, formatted)
			cards[alias] = formatted.replace("Local", "Stranger") if change_alias else formatted
			cards[canonical] = raw.replace("Local", "Stranger") if change_listed else raw
			if duplicate:
				cards[BOOK_PATH + "duplicate.vcf"] = raw.replace("provider-id", duplicate)
			return alias, '"same"'

		def listing():
			return [(h, '"same"') for h in cards if h != alias], [], "token", True

		with (
			patch.object(push, "CardDAVClient", return_value=client),
			patch.object(client, "put_card", side_effect=put),
			patch.object(client, "read_card", side_effect=lambda h: (cards[h], '"same"')),
			patch.object(client, "list_all", side_effect=listing),
			patch.object(client, "multiget", side_effect=lambda paths: [(h, '"same"', cards[h]) for h in paths]),
		):
			if change_alias or change_listed or duplicate:
				self.assertRaises(CardDAVError, self.export)
				self.assertFalse(self.person.reload().carddav_href)
				self.assertTrue(write_intent.has_unresolved(self.account))
				self.assertRaises(CardDAVError, self.export)
				push.run_push(self.person.name)
			else:
				self.export()
				self.assertEqual((self.person.carddav_href, self.person.carddav_uid), (canonical, "provider-id"))
				self.assertFalse(write_intent.has_unresolved(self.account))
			self.assertEqual(len(FakeServer.calls), 1)

	def test_alias_get_disagrees_with_approved_person(self):
		self.alias_export(change_alias=True)

	def test_alias_multiget_disagrees_with_approved_person(self):
		self.alias_export(change_listed=True)

	def test_matching_alias_and_normalised_phone(self):
		self.alias_export()

	def test_two_canonical_copies_of_assigned_uid(self):
		self.alias_export(duplicate="provider-id")

	def test_two_new_identities_with_the_approved_details(self):
		self.alias_export(duplicate="second-id")

	def test_mariadb_rejects_commit_after_put(self):
		# Return a real MariaDB error at the SQL COMMIT boundary, before
		# the transaction that links the Contact can become durable.
		sql = frappe.db.sql

		def reject_commit(query, *args, **kwargs):
			if FakeServer.calls and str(query).strip().upper() == "COMMIT":
				return sql("SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='Simulated commit failure'")
			return sql(query, *args, **kwargs)

		with patch.object(frappe.db, "sql", reject_commit):
			self.assertRaisesRegex(frappe.db.OperationalError, "Simulated commit failure", self.export)
		frappe.db.rollback()
		self.assertTrue(write_intent.has_unresolved(self.account))
		self.assertFalse(self.person.reload().carddav_href)
		self.assertRaises(CardDAVError, push.push_pending, self.account)
		self.assertRaises(CardDAVError, self.export)
		self.assertEqual(len(FakeServer.calls), 1)

	def test_eligible_contact_after_one_hundred_hidden_rows_runs_once(self):
		from davsync.tests.helpers import use_hooks

		self.export()
		doc = self.person
		for i in range(100):
			hidden = make_contact("Hidden", tag())
			frappe.db.set_value("Contact", hidden.name, dict(owner="Guest", carddav_account=self.account,
				carddav_href=BOOK_PATH + f"hidden-{i}.vcf", carddav_uid=tag(), carddav_synced_at=None))
		doc.designation = "Changed"
		doc.save()
		frappe.db.set_value("Contact", doc.name, "carddav_synced_at", None)
		frappe.db.commit()
		self.assertEqual(push.pending_contacts(self.account, "Administrator"), [doc.name])
		use_hooks(self, davsync_contact_adapter=["davsync.tests.test_contacts.SharedByCompany"])
		frappe.db.set_value("Contact", doc.name, {"owner": "Guest", "company_name": "Shared"})
		frappe.db.commit()
		self.assertEqual(push.pending_contacts(self.account, "Administrator"), [doc.name])
		with patch.object(push, "is_visible", return_value=False):
			push.push_pending(self.account)
			self.assertEqual(len(FakeServer.calls), 1)
		push.push_pending(self.account)
		push.push_pending(self.account)
		self.assertEqual(len(FakeServer.calls), 2)
		self.assertEqual(doc.reload().designation, "Changed")

	def collision(self, claim_uid, claim_path, group=False, split=False):
		def put(server, path, text, validator):
			self.assertIsNone(validator)
			canonical = BOOK_PATH + "assigned.vcf"
			uid = push.vcard.parse(text).uid
			assigned = text.replace(uid, "assigned")
			other = text.replace("Local", "Different")
			if not claim_uid:
				other = other.replace(uid, "other")
			if group:
				other = other.replace("END:VCARD", "KIND:group\r\nEND:VCARD")
			FakeServer.cards[path if claim_path else BOOK_PATH + "extra.vcf"] = ('"other"', other)
			if split:
				FakeServer.cards[BOOK_PATH + "separate.vcf"] = ('"separate"', text.replace("Local", "Separate"))
			return canonical, server.put(canonical, assigned, None)

		with patch.object(FakeServer, "put_card", put):
			self.assertRaises(CardDAVError, self.export)
			frappe.db.rollback()
			self.assertTrue(write_intent.has_unresolved(self.account))
			self.assertFalse(self.person.reload().carddav_href or self.person.carddav_uid)
			self.assertRaises(CardDAVError, self.export)
			self.assertRaises(CardDAVError, push.push_pending, self.account)
			self.assertEqual(len(FakeServer.calls), 1)

	def test_requested_uid_collision(self):
		self.collision(True, False)

	def test_requested_path_collision(self):
		self.collision(False, True)

	def test_requested_path_and_uid_collision(self):
		self.collision(True, True)

	def test_two_different_cards_claim_requested_path_and_uid(self):
		self.collision(False, True, split=True)

	def test_group_cannot_claim_requested_path(self):
		self.collision(False, True, group=True)

	def test_group_cannot_claim_requested_uid(self):
		self.collision(True, False, group=True)

	def test_unrelated_group_with_matching_name_allows_first_export(self):
		from davsync.tests.test_contacts import vcf

		FakeServer.cards["team.vcf"] = ('"g"', vcf("group", self.person.first_name, self.person.last_name, "KIND:group"))
		with FakeServer.http_listing(complete=True):
			self.export()
		self.assertTrue(self.person.carddav_href)
		self.assertNotEqual(self.person.carddav_uid, "group")
		self.assertEqual(len(FakeServer.calls), 1)
