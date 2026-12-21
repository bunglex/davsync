from unittest.mock import patch

import frappe

from davsync.carddav import pull, policy, push, vcard, write_intent
from davsync.carddav.client import TransportError
from davsync.tests.helpers import make_contact
from davsync.tests.test_contacts import ContactSyncCase, FakeServer


class TestAutomaticPush(ContactSyncCase):
	def setUp(self):
		super().setUp()
		# Keep the integration fixture's transaction open while allowing the
		# production account_operation() context to complete normally.
		patcher = patch.object(frappe.db, "commit")
		patcher.start()
		self.addCleanup(patcher.stop)

	def queued_job(self, enqueue):
		self.assertEqual(enqueue.call_count, 1)
		self.assertEqual(enqueue.call_args.args[0], f"{push.JOB}.run_push")
		self.assertEqual(enqueue.call_args.kwargs["queue"], "short")
		self.assertEqual(enqueue.call_args.kwargs["deduplicate"], True)
		self.assertEqual(enqueue.call_args.kwargs["enqueue_after_commit"], True)
		contact = enqueue.call_args.kwargs["contact"]
		self.assertEqual(enqueue.call_args.kwargs["job_id"], push.push_job(contact))
		return contact

	def test_contact_save_enqueues_and_worker_updates_one_linked_card(self):
		href = self.card("Automatic", "Update", "TITLE:Before")
		self.pull()
		doc = self.contact_at(href)
		original_etag = doc.carddav_etag
		original_uid = doc.carddav_uid

		with patch.object(frappe, "enqueue") as enqueue:
			doc.designation = "After"
			doc.save()
			self.assertEqual(self.queued_job(enqueue), doc.name)

		push.run_push(doc.name)

		self.assertEqual(FakeServer.calls, [("put", href, original_etag)])
		self.assertEqual(self.remote(href).title, "After")
		doc.reload()
		self.assertEqual(doc.carddav_uid, original_uid)
		self.assertEqual(doc.carddav_href, href)
		self.assertNotEqual(doc.carddav_etag, original_etag)
		self.assertEqual(doc.carddav_etag, FakeServer.cards[href][0])
		self.assertTrue(push.same_card(doc.carddav_raw, FakeServer.cards[href][1]))
		self.assertTrue(doc.carddav_synced_at)
		self.assertFalse(policy.pending(self.account))
		self.assertFalse(write_intent.has_unresolved(self.account))

	def test_scheduled_pull_runs_pending_outbound_update(self):
		href = self.card("Scheduled", "Update", "TITLE:Before")
		self.pull()
		doc = self.contact_at(href)
		original_etag = doc.carddav_etag
		original_uid = doc.carddav_uid
		frappe.db.set_value("Contact", doc.name, "designation", "Scheduled result")
		frappe.db.set_value(
			"Contact",
			doc.name,
			"carddav_synced_at",
			frappe.utils.add_to_date(frappe.utils.now_datetime(), seconds=-60),
		)

		with (
			patch.object(pull, "sync_due", return_value=True),
			patch.object(pull, "is_job_enqueued", return_value=False),
			patch.object(frappe.db, "commit"),
		):
			pull.pull_all()

		self.assertEqual(FakeServer.calls, [("put", href, original_etag)])
		self.assertEqual(self.remote(href).title, "Scheduled result")
		doc.reload()
		self.assertEqual(doc.carddav_uid, original_uid)
		self.assertEqual(doc.carddav_href, href)
		self.assertNotEqual(doc.carddav_etag, original_etag)
		self.assertEqual(doc.carddav_etag, FakeServer.cards[href][0])
		self.assertTrue(push.same_card(doc.carddav_raw, FakeServer.cards[href][1]))
		self.assertTrue(doc.carddav_synced_at)
		self.assertFalse(write_intent.has_unresolved(self.account))

	def test_automatic_creation_reconciles_and_does_not_duplicate(self):
		with patch.object(frappe, "enqueue") as enqueue:
			doc = make_contact("Automatic", "Creation", owner=self.owner)
			self.assertEqual(self.queued_job(enqueue), doc.name)
		frappe.db.set_value("Contact", doc.name, "owner", self.owner)

		with patch.object(push, "log_failure") as log_failure:
			push.run_push(doc.name)
			log_failure.assert_not_called()
		created_href = doc.reload().carddav_href
		first_etag = doc.carddav_etag
		self.assertTrue(created_href)
		self.assertEqual(len(FakeServer.cards), 1)
		self.assertEqual(FakeServer.calls, [("put", created_href, None)])
		self.assertEqual(vcard.parse(FakeServer.cards[created_href][1]).uid, doc.carddav_uid)
		self.assertEqual(doc.carddav_etag, FakeServer.cards[created_href][0])
		self.assertTrue(push.same_card(doc.carddav_raw, FakeServer.cards[created_href][1]))
		self.assertTrue(doc.carddav_synced_at)

		push.run_push(doc.name)

		self.assertEqual(len(FakeServer.cards), 1)
		self.assertEqual(FakeServer.calls, [("put", created_href, None)])
		self.assertEqual(doc.reload().carddav_etag, first_etag)
		self.assertFalse(write_intent.has_unresolved(self.account))

	def test_queued_worker_holds_conflict_for_review(self):
		frappe.db.set_value(policy.ACCOUNT, self.account, "frappe_authoritative", 1)
		href = self.card("Automatic", "Conflict", "TITLE:Accepted")
		self.pull()
		doc = self.contact_at(href)
		_, raw = FakeServer.cards[href]
		FakeServer.cards[href] = FakeServer.new_etag(), raw.replace(
			"END:VCARD", "NOTE:remote change\r\nEND:VCARD"
		)

		with patch.object(frappe, "enqueue") as enqueue:
			doc.designation = "Local change"
			doc.save()
			self.assertEqual(self.queued_job(enqueue), doc.name)

		push.run_push(doc.name)

		self.assertFalse(FakeServer.calls)
		self.assertTrue(policy.pending(self.account, contact_name=doc.name))
		self.assertFalse(write_intent.has_unresolved(self.account))

	def test_queued_worker_retains_davmail_photo_guard(self):
		href = self.card(
			"Automatic", "Photo", "item1.PHOTO;VALUE=uri:https://example.invalid/picture"
		)
		self.pull()
		doc = self.contact_at(href)
		server = FakeServer(self.account)

		with patch.object(frappe, "enqueue") as enqueue:
			doc.designation = "Local change"
			doc.save()
			self.assertEqual(self.queued_job(enqueue), doc.name)

		render = vcard.render

		def change_photo(*args, **kwargs):
			return render(*args, **kwargs).replace(
				"item1.PHOTO;VALUE=uri:https://example.invalid/picture",
				"item1.PHOTO;VALUE=uri:https://example.invalid/changed",
			)

		with (
			patch.object(FakeServer, "davmail", True),
			patch.object(FakeServer, "guarded_member", (server.member(href), doc.carddav_etag)),
			patch.object(vcard, "render", side_effect=change_photo),
			patch.object(frappe.db, "rollback"),
			patch.object(push, "log_failure"),
		):
			push.run_push(doc.name)

		self.assertFalse(FakeServer.calls)
		self.assertFalse(write_intent.has_unresolved(self.account))

	def test_queued_worker_does_not_retry_uncertain_conditional_put(self):
		href = self.card("Automatic", "Retry", "TITLE:Before")
		self.pull()
		doc = self.contact_at(href)

		with patch.object(frappe, "enqueue") as enqueue:
			doc.designation = "After"
			doc.save()
			self.assertEqual(self.queued_job(enqueue), doc.name)

		with (
			patch.object(FakeServer, "put_card", side_effect=TransportError()) as put,
			patch.object(frappe.db, "rollback"),
			patch.object(push, "log_failure"),
		):
			push.run_push(doc.name)

		put.assert_called_once()
		self.assertTrue(write_intent.has_unresolved(self.account))
		self.assertFalse(FakeServer.calls)
