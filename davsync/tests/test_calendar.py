from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from davsync import guard
from davsync.caldav import sync
from davsync.caldav.target import CalendarTarget
from davsync.tests.helpers import guard_commit, make_carddav_account, make_contact, make_user, tag, use_hooks
from davsync.tests.ical_fixtures import calendar, vevent

CALENDAR = "https://cloud.example.test/remote.php/dav/calendars/alice/work/"
CALENDAR_PATH = "/remote.php/dav/calendars/alice/work/"


class FakeClient:
	objects: dict = {}  # noqa: RUF012
	deleted: list = []  # noqa: RUF012
	full = True

	def __init__(self, account):
		self.account = account

	def sync(self, token):
		changed = [(href, etag) for href, (etag, _text) in FakeClient.objects.items()]
		return changed, list(FakeClient.deleted), "cal-token", FakeClient.full

	def multiget(self, hrefs):
		return [(h, *FakeClient.objects[h]) for h in hrefs if h in FakeClient.objects]


class Recorder(CalendarTarget):
	upserts: list = []  # noqa: RUF012

	def existing(self, account, href):
		return {}

	def find(self, account, key):
		return None

	def upsert(self, context, href, etag, event, people, name):
		Recorder.upserts.append((event.key, [p.email for p in people or []]))
		return "created"

	def cancel(self, name):
		return 0


class TestCalendarSync(IntegrationTestCase):
	def setUp(self):
		self.owner = make_user("davsync-calendar@example.test")
		self.account = make_carddav_account(
			owner_user=self.owner, calendar_url=CALENDAR, calendar_enabled=1, calendar_since="2026-01-01"
		).name
		guard_commit(self)
		FakeClient.objects, FakeClient.deleted, FakeClient.full = {}, [], True
		Recorder.upserts = []
		for module, attr, value in (
			(sync, "CalDAVClient", FakeClient),
			(sync, "get_system_timezone", lambda: "Europe/Berlin"),
			(sync, "today", lambda: "2026-07-01"),
		):
			patcher = patch.object(module, attr, value)
			patcher.start()
			self.addCleanup(patcher.stop)

	def add(self, *events):
		href = f"{CALENDAR_PATH}{tag()}.ics"
		FakeClient.objects[href] = (f'"{tag()}"', calendar(*events))
		return href

	def pull(self):
		return sync.pull(self.account)

	def events(self, href):
		return frappe.get_all(
			"Event",
			filters={"caldav_account": self.account, "caldav_href": href},
			fields=["name", "subject", "status", "starts_on", "owner", "event_type"],
		)

	def test_event_with_participants_is_imported_privately(self):
		email = f"guest-{tag()}@example.test"
		contact = make_contact("Gast", "Teilnehmer", emails=[email])
		href = self.add(vevent(f"u-{tag()}", attendees=[(email, "Gast")]))
		self.assertEqual(self.pull()["created"], 1)
		[event] = self.events(href)
		self.assertEqual((event.subject, event.status, event.event_type), ("Abstimmung", "Open", "Private"))
		self.assertEqual(event.owner, self.owner)
		participants = frappe.get_all(
			"Event Participants", filters={"parent": event.name}, pluck="reference_docname"
		)
		self.assertEqual(participants, [contact.name])
		self.assertEqual(self.pull()["skipped"], 1)

	def test_event_without_participants_is_skipped(self):
		href = self.add(vevent(f"u-{tag()}"))
		self.assertEqual(self.pull()["skipped"], 1)
		self.assertEqual(self.events(href), [])

	def test_import_all_imports_events_without_participants(self):
		href = self.add(vevent(f"u-{tag()}"))
		self.pull()
		account = frappe.get_doc("CardDAV Account", self.account)
		account.calendar_import_all = 1
		account.save()
		self.assertTrue(account.calendar_fresh)
		self.assertEqual(self.pull()["created"], 1)
		[event] = self.events(href)
		self.assertEqual((event.status, event.event_type, event.owner), ("Open", "Private", self.owner))

	def test_own_addresses_from_settings_are_no_participants(self):
		frappe.get_single("DAV Sync Settings").update({"self_emails": "me@example.test"}).save()
		self.addCleanup(lambda: frappe.get_single("DAV Sync Settings").update({"self_emails": ""}).save())
		href = self.add(vevent(f"u-{tag()}", attendees=[("me@example.test", "Me")]))
		self.pull()
		self.assertEqual(self.events(href), [])

	def test_ignored_attendee_pattern(self):
		account = frappe.get_doc("CardDAV Account", self.account)
		account.append("ignored_attendees", {"pattern": "*@newsletter.example.test"})
		account.save()
		href = self.add(vevent(f"u-{tag()}", attendees=[("news@newsletter.example.test", "News")]))
		self.pull()
		self.assertEqual(self.events(href), [])

	def test_deleted_object_cancels_event(self):
		href = self.add(vevent(f"u-{tag()}", attendees=[(f"x-{tag()}@example.test", "X")]))
		self.pull()
		FakeClient.objects.pop(href)
		FakeClient.full, FakeClient.deleted = False, [href]
		self.assertEqual(self.pull()["cancelled"], 1)
		self.assertEqual(self.events(href)[0].status, "Cancelled")

	def declined(self):
		return (
			f"ATTENDEE;CN=Owner;PARTSTAT=DECLINED:mailto:{frappe.db.get_value('User', self.owner, 'email')}"
		)

	def test_declined_invitation_is_not_imported(self):
		guest = (f"d-{tag()}@example.test", "D")
		href = self.add(vevent(f"u-{tag()}", attendees=[guest], extra=[self.declined()]))
		self.assertEqual(self.pull()["skipped"], 1)
		self.assertEqual(self.events(href), [])

	def test_declining_later_cancels_the_event(self):
		uid, guest = f"u-{tag()}", (f"l-{tag()}@example.test", "L")
		href = self.add(vevent(uid, attendees=[guest]))
		self.pull()
		FakeClient.objects[href] = (
			'"declined"',
			calendar(vevent(uid, attendees=[guest], extra=[self.declined()])),
		)
		self.pull()
		self.assertEqual(self.events(href)[0].status, "Cancelled")

	def test_accepted_occurrence_of_declined_series_is_imported(self):
		uid, guest = f"series-{tag()}", (f"o-{tag()}@example.test", "O")
		owner = frappe.db.get_value("User", self.owner, "email")
		href = self.add(
			vevent(
				uid,
				start="20260706T100000",
				end="20260706T110000",
				attendees=[guest],
				extra=["RRULE:FREQ=WEEKLY;COUNT=3", self.declined()],
			),
			vevent(
				uid,
				start="20260713T120000",
				end="20260713T130000",
				attendees=[guest],
				extra=[
					"RECURRENCE-ID;TZID=Europe/Berlin:20260713T100000",
					f"ATTENDEE;CN=Owner;PARTSTAT=ACCEPTED:mailto:{owner}",
				],
			),
		)
		self.assertEqual(self.pull()["created"], 1)
		self.assertEqual([str(e.starts_on) for e in self.events(href)], ["2026-07-13 12:00:00"])

	def test_recurring_series_expands_and_can_be_ignored(self):
		uid = f"series-{tag()}"
		href = self.add(
			vevent(
				uid,
				start="20260706T100000",
				end="20260706T110000",
				attendees=[(f"s-{tag()}@example.test", "S")],
				extra=["RRULE:FREQ=WEEKLY;COUNT=3"],
			)
		)
		self.assertEqual(self.pull()["created"], 3)
		ignored = frappe.get_doc(
			{"doctype": "Ignored Calendar Event", "account": self.account, "uid": uid, "title": "S"}
		).insert()
		self.assertEqual({e.status for e in self.events(href)}, {"Cancelled"})
		ignored.delete()
		self.assertIsNone(
			frappe.db.get_value("Calendar Object", {"account": self.account, "href": href}, "etag")
		)
		self.pull()
		self.assertEqual({e.status for e in self.events(href)}, {"Open"})

	def test_mass_cancel_is_blocked(self):
		for _ in range(25):
			self.add(vevent(f"u-{tag()}", attendees=[(f"m-{tag()}@example.test", "M")]))
		self.pull()
		FakeClient.objects = {}
		self.pull()
		self.assertIn("skipped", frappe.db.get_value("CardDAV Account", self.account, "calendar_last_error"))
		self.assertEqual(frappe.db.count("Event", {"caldav_account": self.account, "status": "Cancelled"}), 0)

	def test_target_hook_receives_events(self):
		use_hooks(self, davsync_calendar_target=["davsync.tests.test_calendar.Recorder"])
		uid = f"u-{tag()}"
		self.add(vevent(uid, attendees=[("hook@example.test", "Hook")]))
		self.pull()
		self.assertEqual(Recorder.upserts, [(uid, ["hook@example.test"])])

	def test_changing_calendar_url_forces_full_listing(self):
		account = frappe.get_doc("CardDAV Account", self.account)
		account.calendar_sync_token = "old"
		account.calendar_url = CALENDAR.replace("work", "other")
		account.save()
		account.reload()
		self.assertEqual((account.calendar_fresh, account.calendar_url_changed), (1, 1))
		self.assertFalse(account.calendar_sync_token)

	def test_partial_full_listing_preserves_denied_event_and_checkpoint(self):
		from davsync.caldav.client import CalDAVClient
		from davsync.carddav.client import CardDAVError
		from davsync.tests.test_caldav_client import multistatus
		from davsync.tests.test_carddav_client import entry

		visible, denied = [self.add(vevent(tag(), attendees=[("x@example.test", "X")])) for _ in range(2)]
		self.assertEqual(self.pull()["created"], 2)
		before = self.events(denied)
		account = frappe.get_doc("CardDAV Account", self.account)
		old = account.calendar_last_sync
		client = CalDAVClient(self.account)
		tag_value = FakeClient.objects[visible][0]
		for denied_response in (entry(denied, "", "403 Denied"), entry(denied),
			f"<d:response><d:href>{denied}</d:href><d:status>HTTP/1.1 403 Denied</d:status></d:response>"):
			token = multistatus(entry(CALENDAR_PATH, "<d:sync-token>bad</d:sync-token>"))
			listing = multistatus(entry(visible, f"<d:getetag>{tag_value}</d:getetag>"), denied_response)
			with self.subTest(response=denied_response), patch.object(
				sync, "CalDAVClient", return_value=client
			), patch.object(client, "request", side_effect=[token, listing]), patch.object(
				client, "multiget", side_effect=FakeClient(self.account).multiget
			):
				self.assertRaises(CardDAVError, sync.pull, self.account, initial=True)
				self.assertEqual(self.events(denied), before)
				self.assertIn(denied, sync.known_objects(self.account))
				self.assertEqual((account.reload().calendar_sync_token, account.calendar_last_sync), ("cal-token", old))

	def test_address_book_cannot_cancel_series_or_advance_checkpoint(self):
		from davsync.caldav.client import CalDAVClient
		from davsync.carddav.client import CardDAVError
		from davsync.tests.test_caldav_client import multistatus
		from davsync.tests.test_carddav_client import entry

		href = self.add(vevent(tag(), attendees=[("x@example.test", "X")], extra=["RRULE:FREQ=WEEKLY;COUNT=3"]))
		self.assertEqual(self.pull()["created"], 3)
		before, mapping = self.events(href), sync.known_objects(self.account)
		fields = ["calendar_sync_token", "calendar_last_sync"]
		checkpoint = frappe.db.get_value("CardDAV Account", self.account, fields)
		client = CalDAVClient(self.account)
		book = '<c:addressbook xmlns:c="urn:ietf:params:xml:ns:carddav"/>'

		def root(kind):
			props = f"<d:resourcetype><d:collection/>{kind}</d:resourcetype><d:sync-token>next</d:sync-token>"
			return multistatus(entry(CALENDAR_PATH, props))

		with patch.object(sync, "CalDAVClient", return_value=client):
			with patch.object(client.session, "request", side_effect=[root(book), multistatus()]) as request:
				self.assertRaises(CardDAVError, sync.pull, self.account, initial=True)
				self.assertEqual([call.args[0] for call in request.call_args_list], ["PROPFIND"])
			self.assertEqual(self.events(href), before)
			self.assertEqual(sync.known_objects(self.account), mapping)
			self.assertEqual(frappe.db.get_value("CardDAV Account", self.account, fields), checkpoint)
			etag = FakeClient.objects[href][0]
			report = multistatus(entry(href, f"<d:getetag>{etag}</d:getetag>"))
			with patch.object(client.session, "request", side_effect=[root("<cal:calendar/>"), report]), patch.object(
				client, "multiget", side_effect=FakeClient(self.account).multiget
			):
				self.assertFalse(sync.pull(self.account, initial=True)["failed"])
			self.assertEqual(self.events(href), before)
			self.assertEqual(sync.known_objects(self.account), mapping)
			self.assertEqual(frappe.db.get_value("CardDAV Account", self.account, fields[0]), "next")

	def test_bad_download_holds_absences_and_mapping(self):
		from davsync.carddav.client import CardDAVError

		old = self.add(vevent(tag(), attendees=[("x@example.test", "X")]))
		self.pull()
		FakeClient.objects.pop(old)
		path = self.add(vevent(tag(), attendees=[("y@example.test", "Y")]))
		etag, text = FakeClient.objects[path]
		item = (path, etag, text)
		frappe.db.set_value("CardDAV Account", self.account, "calendar_sync_token", "prior")
		for batch in ([], [item, item], [(path, "", text)], [(path, '"changed"', text)],
			[(old, etag, text)], [(path, etag, "BEGIN:VCALENDAR")], [(path, etag, text.replace("UID:", "X:"))],
			[(path, etag, calendar(vevent("one"), vevent("one")))],
			[(path, etag, calendar(vevent("one", start="invalid")))]):
			with self.subTest(size=len(batch)), patch.object(FakeClient, "multiget", return_value=batch):
				self.assertRaises(CardDAVError, self.pull)
				self.assertEqual(self.events(old)[0].status, "Open")
				self.assertIn(old, sync.known_objects(self.account))
				self.assertEqual(frappe.db.get_value("CardDAV Account", self.account, "calendar_sync_token"), "prior")

	def test_partial_refetch_cannot_cancel_an_existing_event(self):
		from davsync.carddav.client import CardDAVError

		href = self.add(vevent(tag(), attendees=[("x@example.test", "X")]))
		self.pull()
		original = self.events(href)
		cancelled = calendar(vevent(tag(), extra=["STATUS:CANCELLED"]))
		with patch.object(FakeClient, "multiget", return_value=[(href, '"different"', cancelled)]):
			self.assertRaises(CardDAVError, sync.refetch, self.account, [href, CALENDAR_PATH + "missing.ics"])
		self.assertEqual(self.events(href), original)
		self.assertEqual(sync.known_objects(self.account)[href].etag, FakeClient.objects[href][0])

	def test_failed_delta_retries_before_deletion_and_checkpoint(self):
		href = self.add(vevent(tag(), attendees=[("x@example.test", "X")]))
		self.pull()
		FakeClient.objects.pop(href)
		FakeClient.full, FakeClient.deleted = False, [href]
		new = self.add(vevent(tag(), attendees=[("y@example.test", "Y")]))
		frappe.db.set_value("CardDAV Account", self.account, "calendar_sync_token", "prior")
		with patch.object(sync, "apply_object", side_effect=ValueError("local save failed")):
			for _ in range(2):
				self.assertEqual(self.pull()["failed"], 1)
				self.assertIn(href, sync.known_objects(self.account))
				self.assertEqual(self.events(href)[0].status, "Open")
				self.assertEqual(frappe.db.get_value("CardDAV Account", self.account, "calendar_sync_token"), "prior")
		counts = self.pull()
		self.assertEqual((counts["created"], counts["cancelled"]), (1, 1))
		self.assertEqual(self.events(new)[0].status, "Open")
		self.assertFalse(sync.known_objects(self.account)[new].failed)
		self.assertEqual(frappe.db.get_value("CardDAV Account", self.account, "calendar_sync_token"), "cal-token")

	def test_calendar_alias_is_not_absent_and_delta_deletion_cancels_once(self):
		href = self.add(vevent(tag(), attendees=[("x@example.test", "X")]))
		self.pull()
		alias = href.split("/")[-1].replace(".ics", "%2Eics")
		FakeClient.objects[alias] = FakeClient.objects.pop(href)
		self.assertEqual(self.pull()["cancelled"], 0)
		self.assertEqual(self.events(href)[0].status, "Open")
		FakeClient.objects.clear()
		FakeClient.full, FakeClient.deleted = False, [alias]
		self.assertEqual(self.pull()["cancelled"], 1)
		self.assertEqual(self.pull()["cancelled"], 0)

	def test_duplicate_uid_at_unchanged_path_holds_other_absences_until_a_real_move(self):
		from davsync.carddav.client import CardDAVError

		event = vevent(tag(), attendees=[("x@example.test", "X")])
		first = self.add(event)
		missing = self.add(vevent(tag(), attendees=[("y@example.test", "Y")]))
		self.pull()
		before = self.events(first)
		FakeClient.objects.pop(missing)
		second = self.add(event)
		frappe.db.set_value("CardDAV Account", self.account, "calendar_sync_token", "prior")
		self.assertRaises(CardDAVError, self.pull)
		self.assertEqual(self.events(first), before)
		self.assertEqual(self.events(missing)[0].status, "Open")
		self.assertNotIn(second, sync.known_objects(self.account))
		self.assertEqual(frappe.db.get_value("CardDAV Account", self.account, "calendar_sync_token"), "prior")
		FakeClient.objects.pop(first)
		self.assertEqual(self.pull()["cancelled"], 1)
		self.assertEqual(self.events(second)[0].name, before[0].name)
		self.assertEqual(self.events(second)[0].status, "Open")
		self.assertEqual(self.events(missing)[0].status, "Cancelled")

	def test_changed_calendar_keeps_previous_even_if_stale(self):
		href = self.add(vevent(tag(), attendees=[("x@example.test", "X")]))
		self.pull()
		sync.remember(self.account, href, "")
		account = frappe.get_doc("CardDAV Account", self.account)
		account.calendar_url = CALENDAR.replace("work", "other")
		account.save()
		FakeClient.objects.clear()
		self.assertEqual(self.pull()["cancelled"], 0)
		self.assertEqual(self.events(href)[0].status, "Open")
		self.assertNotIn(href, sync.known_objects(self.account))
		self.assertFalse(account.reload().calendar_url_changed)

	def test_changed_calendar_reusing_a_relative_url_keeps_the_old_series(self):
		href = "meeting.ics"
		people = [("x@example.test", "X")]
		FakeClient.objects[href] = ('"old"', calendar(
			vevent(tag(), attendees=people, extra=["RRULE:FREQ=WEEKLY;COUNT=2"])))
		self.assertEqual(self.pull()["created"], 2)
		before = self.events(href)
		account = frappe.get_doc("CardDAV Account", self.account)
		account.calendar_url = CALENDAR.replace("work", "other")
		account.save()
		FakeClient.objects[href] = ('"new"', calendar(vevent(tag(), attendees=people)))
		with patch.object(FakeClient, "multiget") as fetch:
			sync.refresh_recurring(self.account)
			fetch.assert_not_called()
		counts = self.pull()
		self.assertEqual((counts["created"], counts["cancelled"]), (1, 0))
		self.assertEqual(self.events(href), before)
		self.assertEqual(self.events(account.calendar_url + href)[0].status, "Open")
		with patch.object(FakeClient, "multiget") as fetch:
			sync.refresh_recurring(self.account)
			fetch.assert_not_called()
		FakeClient.objects.clear()
		self.assertEqual(self.pull()["cancelled"], 1)
		self.assertEqual(self.events(href), before)

	def test_current_recurring_series_still_refreshes(self):
		href = self.add(vevent(tag(), attendees=[("x@example.test", "X")],
			extra=["RRULE:FREQ=WEEKLY;COUNT=2"]))
		self.assertEqual(self.pull()["created"], 2)
		with patch.object(FakeClient, "multiget", wraps=FakeClient(self.account).multiget) as fetch:
			sync.refresh_recurring(self.account)
			fetch.assert_called_once_with([href])
		self.assertEqual(len(self.events(href)), 2)

	def test_complete_empty_calendar_cancels_missing_event(self):
		href = self.add(vevent(tag(), attendees=[("x@example.test", "X")]))
		self.pull()
		FakeClient.objects.clear()
		self.assertEqual(self.pull()["cancelled"], 1)
		self.assertEqual(self.events(href)[0].status, "Cancelled")
		self.assertNotIn(href, sync.known_objects(self.account))

	def switch(self):
		account = frappe.get_doc("CardDAV Account", self.account)
		account.calendar_url = CALENDAR.replace("work", "other")
		account.save()
		return account.reload()

	def test_switched_collection_cannot_claim_retained_uid(self):
		from davsync.carddav.client import CardDAVError

		people = [("owner@example.test", "Visitor")]
		uid = tag()
		for path in ("same.ics", "different.ics"):
			with self.subTest(path=path):
				frappe.db.savepoint("calendar_switch")
				FakeClient.objects = {"same.ics": ('"old"', calendar(vevent(uid, attendees=people)))}
				self.assertEqual(self.pull()["created"], 1)
				before = self.events("same.ics")
				account = self.switch()
				known = sync.known_objects(self.account)
				FakeClient.objects = {path: ('"new"', calendar(vevent(uid, attendees=people)).replace("Abstimmung", "New"))}
				self.assertRaises(CardDAVError, self.pull)
				self.assertEqual(self.events("same.ics"), before)
				self.assertEqual(sync.known_objects(self.account), known)
				self.assertTrue(account.reload().calendar_url_changed)
				self.assertFalse(account.calendar_sync_token)
				frappe.db.rollback(save_point="calendar_switch")

	def test_later_delta_cannot_claim_retained_recurring_uid(self):
		from davsync.carddav.client import CardDAVError

		event = vevent(tag(), attendees=[("owner@example.test", "Visitor")], extra=["RRULE:FREQ=WEEKLY;COUNT=2"])
		old = self.add(event)
		self.assertEqual(self.pull()["created"], 2)
		before = self.events(old)
		self.switch()
		FakeClient.objects.clear()
		self.assertFalse(self.pull()["cancelled"])
		FakeClient.full = False
		FakeClient.objects["later.ics"] = ('"changed"', calendar(event))
		frappe.db.set_value("CardDAV Account", self.account, "calendar_sync_token", "prior")
		self.assertRaises(CardDAVError, self.pull)
		self.assertEqual(self.events(old), before)
		self.assertFalse(sync.known_objects(self.account))
		self.assertEqual(frappe.db.get_value("CardDAV Account", self.account, "calendar_sync_token"), "prior")

	def test_removing_old_ignore_does_not_restore_a_mapping(self):
		uid = tag()
		href = "shared.ics"
		FakeClient.objects[href] = ('"old"', calendar(vevent(uid, attendees=[("x@example.test", "X")],
			extra=["RRULE:FREQ=WEEKLY;COUNT=2"])))
		self.assertEqual(self.pull()["created"], 2)
		ignored = frappe.get_doc(doctype="Ignored Calendar Event", account=self.account, uid=uid, title="Old").insert()
		before = self.events(href)
		self.switch()
		FakeClient.objects.clear()
		self.pull()
		ignored.delete()
		self.assertFalse(sync.known_objects(self.account))
		with patch.object(FakeClient, "multiget") as fetch:
			sync.refresh_recurring(self.account)
			fetch.assert_not_called()
		self.assertEqual(self.events(href), before)

	def long_series(self, length):
		from davsync.carddav.client import CardDAVError

		uid = "U" * length
		event = vevent(uid, attendees=[("x@example.test", "X")], extra=["RRULE:FREQ=WEEKLY;COUNT=2"])
		first = self.add(event)
		self.assertEqual(self.pull()["created"], 2)
		before = self.events(first)
		original = sync.known_objects(self.account)
		second = self.add(event)
		frappe.db.set_value("CardDAV Account", self.account, "calendar_sync_token", "prior")
		self.assertRaises(CardDAVError, self.pull)
		self.assertEqual(self.events(first), before)
		self.assertEqual(sync.known_objects(self.account), original)
		self.assertEqual(frappe.db.get_value("CardDAV Account", self.account, "calendar_sync_token"), "prior")
		duplicate = FakeClient.objects.pop(second)
		self.assertFalse(self.pull()["cancelled"])
		self.assertEqual(self.events(first), before)
		FakeClient.objects = {second: duplicate}
		self.assertEqual(self.pull()["updated"], 2)
		self.assertEqual({e.name for e in self.events(second)}, {e.name for e in before})
		self.assertFalse(self.events(first))
		self.assertEqual(set(sync.known_objects(self.account)), {second})
		self.assertFalse(sync.refresh_recurring(self.account)["failed"])

	def test_series_uid_200(self):
		self.long_series(200)

	def test_series_uid_201(self):
		self.long_series(201)

	def moved_series(self, count, *, full, cancelled=False):
		from datetime import datetime, timedelta

		uid = tag()
		guests = [("guest@example.test", "Guest")]
		master = vevent(uid, attendees=guests, extra=[f"RRULE:FREQ=HOURLY;COUNT={count}"])

		def exception(index):
			start = datetime(2026, 7, 15, 10) + timedelta(hours=index)
			end = start + timedelta(hours=1)
			key = start.strftime("%Y%m%dT%H%M%S")
			return vevent(uid, key, end.strftime("%Y%m%dT%H%M%S"), attendees=guests,
				extra=[f"RECURRENCE-ID;TZID=Europe/Berlin:{key}", "STATUS:CANCELLED"])

		old = self.add(master)
		self.assertEqual(self.pull()["created"], count)
		supported = calendar(master, exception(1)) if cancelled else calendar(master)
		if cancelled:
			FakeClient.objects[old] = ('"exception"', supported)
			self.pull()
		before = sync.known_objects(self.account)
		fields = ["name", "caldav_uid", "status", "starts_on", "ends_on"]

		def states():
			return frappe.get_all("Event", filters={"caldav_account": self.account},
				fields=fields, order_by="name")

		events = states()
		self.assertEqual(len(events), count)
		self.assertEqual(sum(e.status == "Cancelled" for e in events), int(cancelled))
		FakeClient.objects.clear()
		FakeClient.full, FakeClient.deleted = full, [] if full else [old]
		new = self.add(master, *(exception(i) for i in range(1000)))
		frappe.db.set_value("CardDAV Account", self.account, "calendar_sync_token", "prior")
		checkpoint = ["calendar_sync_token", "calendar_last_sync"]
		prior = frappe.db.get_value("CardDAV Account", self.account, checkpoint)
		for _ in range(2):
			result = self.pull()
			self.assertEqual((result["limited"], result["failed"], result["cancelled"]), (1, 1, 0))
			self.assertEqual(sync.known_objects(self.account), before)
			self.assertEqual(states(), events)
			self.assertEqual(len(self.events(old)), count)
			self.assertEqual(frappe.db.get_value("CardDAV Account", self.account, checkpoint), prior)
			self.assertTrue(frappe.db.get_value("CardDAV Account", self.account, "calendar_last_error"))
		# A failed move cannot leave a skip marker, even for a retry of the same ETag.
		retry_etag = '"supported"' if full else FakeClient.objects[new][0]
		FakeClient.objects[new] = (retry_etag, supported)
		result = self.pull()
		self.assertFalse(result["failed"] or result["created"] or result["cancelled"])
		self.assertEqual(states(), events)
		self.assertEqual(len(self.events(new)), count)
		current = sync.known_objects(self.account)
		self.assertEqual(set(current), {new})
		self.assertEqual(current[new].etag, retry_etag)
		self.assertFalse(current[new].failed or current[new].skipped)
		self.assertEqual(frappe.db.get_value("CardDAV Account", self.account, "calendar_sync_token"), "cal-token")
		self.assertFalse(frappe.db.get_value("CardDAV Account", self.account, "calendar_last_error"))
		FakeClient.deleted = []
		self.assertEqual(self.pull()["skipped"], 1)
		self.assertEqual(states(), events)

	def test_limited_move_full_listing(self):
		self.moved_series(2, full=True)

	def test_limited_move_delta(self):
		self.moved_series(2, full=False)

	def test_limited_move_full_listing_at_occurrence_limit(self):
		self.moved_series(500, full=True)

	def test_limited_move_delta_with_cancelled_exception_at_occurrence_limit(self):
		self.moved_series(500, full=False, cancelled=True)

	def test_local_failure_during_move_rolls_back_and_retries(self):
		event = vevent(tag(), attendees=[("guest@example.test", "Guest")], extra=["RRULE:FREQ=DAILY;COUNT=2"])
		old = self.add(event)
		self.pull()
		previous = self.events(old)
		FakeClient.objects.clear()
		new = self.add(event)
		with patch.object(CalendarTarget, "finish_move", side_effect=ValueError("local failure")):
			self.assertEqual(self.pull()["failed"], 1)
		self.assertEqual(set(sync.known_objects(self.account)), {old})
		self.assertEqual(self.events(old), previous)
		self.assertFalse(self.pull()["failed"])
		self.assertEqual({e.name for e in self.events(new)}, {e.name for e in previous})
		self.assertEqual(set(sync.known_objects(self.account)), {new})

	def test_unsupported_at_same_url_keeps_skip_and_deletion_behaviour(self):
		uid = tag()
		old = self.add(vevent(uid, attendees=[("guest@example.test", "Guest")]))
		self.pull()
		previous = self.events(old)
		excess = vevent(uid, extra=["RRULE:FREQ=DAILY;COUNT=2"] * 6)
		FakeClient.objects[old] = ('"limited"', calendar(excess))
		self.assertEqual(self.pull()["limited"], 1)
		self.assertTrue(sync.known_objects(self.account)[old].skipped)
		self.assertEqual(self.pull()["skipped"], 1)
		self.assertEqual(self.events(old), previous)
		FakeClient.objects.clear()
		self.assertEqual(self.pull()["cancelled"], 1)
		self.assertFalse(sync.known_objects(self.account))

	def test_shortened_series_moves_as_one_and_can_be_refetched(self):
		uid = "U" * 201

		def recurring(count):
			return vevent(uid, attendees=[("guest@example.test", "Guest")],
				extra=[f"RRULE:FREQ=WEEKLY;COUNT={count}"])

		first = self.add(recurring(3))
		self.assertEqual(self.pull()["created"], 3)
		names = {row.name for row in self.events(first)}
		FakeClient.objects.clear()
		second = self.add(recurring(2))
		self.assertEqual(self.pull()["cancelled"], 1)
		self.assertFalse(sync.refresh_recurring(self.account)["failed"])
		self.assertEqual(set(sync.known_objects(self.account)), {second})
		FakeClient.objects[second] = ('"longer"', calendar(recurring(3)))
		self.assertFalse(self.pull()["failed"])
		self.assertEqual({row.name for row in self.events(second) if row.status == "Open"}, names)

	def test_partial_switch_and_failed_switch_keep_original_inventory(self):
		from davsync.carddav.client import CardDAVError

		people = [("participant@example.test", "Guest")]
		old = self.add(vevent(tag(), attendees=people))
		self.pull()
		before = self.events(old)
		mappings = sync.known_objects(self.account)
		account = self.switch()
		FakeClient.objects = {f"{i}.ics": ('"new"', calendar(vevent(tag(), attendees=people))) for i in range(2)}
		FakeClient.full = False
		self.assertRaises(CardDAVError, self.pull)
		FakeClient.full = True
		download = FakeClient(self.account).multiget
		with patch.object(FakeClient, "multiget", side_effect=lambda hrefs: download(hrefs[:1])):
			self.assertRaises(CardDAVError, self.pull)
		with patch.object(sync, "apply_object", side_effect=[{}, RuntimeError("Unwritable Event")]):
			self.assertEqual(self.pull()["failed"], 1)
		self.assertEqual(self.events(old), before)
		self.assertEqual(sync.known_objects(self.account), mappings)
		self.assertTrue(account.reload().calendar_url_changed)
		self.assertFalse(account.calendar_sync_token)
		self.assertEqual(self.pull()["created"], 2)
		self.assertEqual(self.events(old), before)
		self.assertFalse(account.reload().calendar_url_changed)

	def test_switch_scopes_lookups_and_ignore_changes_even_when_filename_recurs(self):
		from davsync.carddav.client import CardDAVError

		old, uid = "same.ics", tag()
		people = [("participant@example.test", "Guest")]
		FakeClient.objects = {old: ('"old"', calendar(vevent(uid, attendees=people)))}
		self.pull()
		before = self.events(old)
		target = sync.get_target()
		self.assertEqual(target.find(self.account, uid), before[0].name)
		account = self.switch()
		self.assertFalse(target.find(self.account, uid))
		self.assertFalse(target.existing(self.account, old))
		with patch.object(FakeClient, "multiget") as fetch:
			self.assertRaises(CardDAVError, sync.refetch, self.account, [old])
			fetch.assert_not_called()
		FakeClient.objects = {old: ('"current"', calendar(vevent(tag(), attendees=people)))}
		self.assertEqual(self.pull()["created"], 1)
		active = account.calendar_url + old
		mapped = sync.known_objects(self.account)
		self.assertEqual(set(mapped), {active})
		self.assertFalse(target.series(self.account, uid))
		ignored = frappe.get_doc(doctype="Ignored Calendar Event", account=self.account, uid=uid, title="Old").insert()
		ignored.delete()
		sync.request_refetch(self.account, [old])
		self.assertEqual(sync.known_objects(self.account), mapped)
		self.assertEqual(self.events(old), before)
		self.assertEqual(self.events(active)[0].status, "Open")
		FakeClient.objects.clear()
		self.assertEqual(self.pull()["cancelled"], 1)
		self.assertEqual(self.events(old), before)

	def test_reused_path_with_changed_uid_cannot_cancel_a_current_event(self):
		from davsync.carddav.client import CardDAVError

		first = self.add(vevent(tag(), attendees=[("g@example.test", "Guest")]))
		self.pull()
		before = self.events(first)
		mapped = sync.known_objects(self.account)
		FakeClient.objects[first] = ('"new"', calendar(vevent(tag(), extra=["STATUS:CANCELLED"])))
		for action in (self.pull, lambda: sync.refetch(self.account, [first])):
			self.assertRaises(CardDAVError, action)
			self.assertEqual(self.events(first), before)
			self.assertEqual(sync.known_objects(self.account), mapped)

	def test_long_ignored_uid_and_recurrence_refresh_use_stored_key(self):
		uid = "a" * 201
		first = self.add(vevent(uid, attendees=[("g@example.test", "Guest")],
			extra=["RRULE:FREQ=WEEKLY;COUNT=2"]))
		self.assertEqual(self.pull()["created"], 2)
		ignored = frappe.get_doc(doctype="Ignored Calendar Event", account=self.account, uid=uid, title="Test").insert()
		self.assertEqual({row.status for row in self.events(first)}, {"Cancelled"})
		self.assertEqual(sync.refetch(self.account, [first])["skipped"], 2)
		ignored.delete()
		self.assertIsNone(sync.known_objects(self.account)[first].etag)
		self.assertEqual(self.pull()["updated"], 2)
		self.assertEqual({row.status for row in self.events(first)}, {"Open"})


class TestEventUidIndex(IntegrationTestCase):
	def make_event(self, account, uid):
		with guard.trusted():
			return frappe.get_doc(
				{
					"doctype": "Event",
					"subject": "Index",
					"starts_on": "2026-07-15 10:00:00",
					"caldav_account": account,
					"caldav_uid": uid,
				}
			).insert()

	def test_uid_is_unique_per_account_only(self):
		first, second = make_carddav_account().name, make_carddav_account().name
		uid = f"shared-{tag()}"
		self.make_event(first, uid)
		self.make_event(second, uid)
		with self.assertRaises(frappe.UniqueValidationError):
			self.make_event(first, uid)
