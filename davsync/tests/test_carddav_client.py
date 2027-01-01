from unittest.mock import patch

import requests
from frappe.tests import IntegrationTestCase

from davsync.carddav import client as client_module
from davsync.carddav.client import CardDAVClient, CardDAVError, PreconditionFailed
from davsync.tests.helpers import guard_commit, make_carddav_account

PASSWORD = "app-pw-9f8e7d6c"
BOOK = "https://cloud.example.test/remote.php/dav/addressbooks/users/alice/contacts/"
BOOK_PATH = "/remote.php/dav/addressbooks/users/alice/contacts/"
NS = 'xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav" xmlns:cs="http://calendarserver.org/ns/"'


class FakeResponse:
	def __init__(self, body="", status_code=207, headers=None):
		self.content = body.encode()
		self.status_code = status_code
		self.headers = headers or {}

	def iter_content(self, size):
		yield self.content

	def close(self):
		pass


def multistatus(*responses, token=None):
	tail = f"<d:sync-token>{token}</d:sync-token>" if token else ""
	return FakeResponse(
		f'<?xml version="1.0"?><d:multistatus {NS}>{"".join(responses)}{tail}</d:multistatus>'
	)


def entry(href, props="", status="200 OK"):
	return (
		f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>{props}</d:prop>"
		f"<d:status>HTTP/1.1 {status}</d:status></d:propstat></d:response>"
	)


def gone(href):
	return f"<d:response><d:href>{href}</d:href><d:status>HTTP/1.1 404 Not Found</d:status></d:response>"


def book(name, display):
	return entry(
		f"/remote.php/dav/addressbooks/users/alice/{name}/",
		f"<d:displayname>{display}</d:displayname><d:resourcetype><d:collection/><card:addressbook/></d:resourcetype>",
	)


class TestCardDAVClient(IntegrationTestCase):
	def setUp(self):
		account = make_carddav_account(app_password=PASSWORD, address_book_url=BOOK)
		self.client = CardDAVClient(account.name)
		guard_commit(self)
		patcher = patch.object(client_module, "sleep")
		self.sleep = patcher.start()
		self.addCleanup(patcher.stop)

	def patched(self, responses):
		queue = list(responses)
		return patch.object(
			requests.Session, "request", autospec=True, side_effect=lambda *a, **k: queue.pop(0)
		)

	def test_discover_prefers_contacts_book(self):
		principal = entry(
			"/remote.php/dav/",
			"<d:current-user-principal><d:href>/remote.php/dav/principals/users/alice/</d:href></d:current-user-principal>",
		)
		home = entry(
			"/remote.php/dav/principals/users/alice/",
			"<card:addressbook-home-set><d:href>/remote.php/dav/addressbooks/users/alice/</d:href></card:addressbook-home-set>",
		)
		listing = multistatus(
			entry(
				"/remote.php/dav/addressbooks/users/alice/",
				"<d:resourcetype><d:collection/></d:resourcetype>",
			),
			book("zzz", "Other"),
			book("contacts", "Kontakte"),
		)
		with self.patched([multistatus(principal), multistatus(home), listing]) as request:
			url = self.client.discover_address_book()
		self.assertEqual(url, "https://cloud.example.test/remote.php/dav/addressbooks/users/alice/contacts/")
		self.assertEqual(
			request.call_args_list[2].args[2],
			"https://cloud.example.test/remote.php/dav/addressbooks/users/alice/",
		)
		self.assertEqual(request.call_args_list[0].args[1], "PROPFIND")

	def test_discover_falls_back_to_first_book(self):
		principal = entry("/", "<d:current-user-principal><d:href>/p/</d:href></d:current-user-principal>")
		home = entry("/p/", "<card:addressbook-home-set><d:href>/ab/</d:href></card:addressbook-home-set>")
		listing = multistatus(
			entry(
				"/ab/x/",
				"<d:displayname>X</d:displayname><d:resourcetype><card:addressbook/></d:resourcetype>",
			)
		)
		with self.patched([multistatus(principal), multistatus(home), listing]):
			self.assertEqual(self.client.discover_address_book(), "https://cloud.example.test/ab/x/")

	def test_sync_parses_changes_and_deletions(self):
		href = "/remote.php/dav/addressbooks/users/alice/contacts/a.vcf"
		response = multistatus(
			entry(href, '<d:getetag>"e1"</d:getetag>'),
			gone("/remote.php/dav/addressbooks/users/alice/contacts/b.vcf"),
			token="tok-2",
		)
		with self.patched([response]) as request:
			changed, deleted, token, full = self.client.sync("tok-1")
		self.assertFalse(full)
		self.assertEqual(changed, [(href, '"e1"')])
		self.assertEqual(deleted, ["/remote.php/dav/addressbooks/users/alice/contacts/b.vcf"])
		self.assertEqual(token, "tok-2")
		self.assertEqual(request.call_args.args[1], "REPORT")
		self.assertIn(b"tok-1", request.call_args.kwargs["data"])

	def test_invalid_token_falls_back_to_full_listing(self):
		for status in (403, 409):
			listing = multistatus(
				entry(
					BOOK_PATH,
					"<d:resourcetype><d:collection/><card:addressbook/></d:resourcetype><d:sync-token>fresh</d:sync-token>",
				),
				entry(f"{BOOK_PATH}a.vcf", '<d:getetag>"e1"</d:getetag>'),
			)
			with self.patched([FakeResponse("", status), listing]) as request:
				result = self.client.sync("stale")
			self.assertEqual(result, ([(f"{BOOK_PATH}a.vcf", '"e1"')], [], "fresh", True))
			self.assertEqual(request.call_args.args[1], "PROPFIND")
			self.assertEqual(request.call_args.kwargs["headers"]["Depth"], "1")

	def test_no_token_lists_everything(self):
		listing = multistatus(book("contacts", "Contacts"),
			entry(f"{BOOK_PATH}a.vcf", '<d:getetag>"e1"</d:getetag>'))
		with self.patched([listing]) as request:
			changed, _, token, full = self.client.sync(None)
		self.assertTrue(full)
		self.assertEqual(changed, [(f"{BOOK_PATH}a.vcf", '"e1"')])
		self.assertEqual(token, "")
		self.assertEqual(request.call_args.args[1], "PROPFIND")

	def test_multiget_returns_vcards(self):
		data = "<card:address-data>BEGIN:VCARD\nFN:A\nEND:VCARD\n</card:address-data>"
		response = multistatus(
			entry(f"{BOOK_PATH}a.vcf", f'<d:getetag>"e1"</d:getetag>{data}'), gone(f"{BOOK_PATH}b.vcf")
		)
		with self.patched([response]):
			self.assertRaises(CardDAVError, self.client.multiget, [f"{BOOK_PATH}a.vcf", f"{BOOK_PATH}b.vcf"])
		with self.patched([multistatus(entry(f"{BOOK_PATH}a.vcf", f'<d:getetag>"e1"</d:getetag>{data}'))]):
			result = self.client.multiget([f"{BOOK_PATH}a.vcf"])
		self.assertEqual(result, [(f"{BOOK_PATH}a.vcf", '"e1"', "BEGIN:VCARD\nFN:A\nEND:VCARD\n")])

	def test_put_sends_if_match_and_returns_etag(self):
		with self.patched([FakeResponse("", 204, {"ETag": '"e2"'})]) as request:
			etag = self.client.put(f"{BOOK_PATH}a.vcf", "BEGIN:VCARD\nEND:VCARD\n", '"e1"')
		self.assertEqual(etag, '"e2"')
		headers = request.call_args.kwargs["headers"]
		self.assertEqual(headers["If-Match"], '"e1"')
		self.assertNotIn("If-None-Match", headers)
		self.assertEqual(request.call_args.args[2], BOOK + "a.vcf")

	def test_put_without_etag_creates_only(self):
		with self.patched([FakeResponse("", 201, {"ETag": '"e1"'})]) as request:
			self.client.put(f"{BOOK_PATH}a.vcf", "x", None)
		self.assertEqual(request.call_args.kwargs["headers"]["If-None-Match"], "*")

	def test_put_without_etag_header_reads_it_back(self):
		listing = multistatus(entry(f"{BOOK_PATH}a.vcf", '<d:getetag>"e9"</d:getetag>'))
		with self.patched([FakeResponse("", 201), listing]):
			self.assertEqual(self.client.put(f"{BOOK_PATH}a.vcf", "x", None), '"e9"')

	def test_put_412_raises_precondition_failed(self):
		with self.patched([FakeResponse("", 412)]):
			with self.assertRaises(PreconditionFailed):
				self.client.put(f"{BOOK_PATH}a.vcf", "x", '"old"')

	def test_even_an_exact_etag_does_not_authorise_delete(self):
		with self.patched([]) as request:
			with self.assertRaisesRegex(CardDAVError, "unavailable"):
				self.client.delete(f"{BOOK_PATH}a.vcf", '"e1"')
			request.assert_not_called()

	def test_retries_server_errors_then_succeeds(self):
		with self.patched([FakeResponse("", 503), FakeResponse("", 204, {"ETag": '"e"'})]) as request:
			self.client.put(f"{BOOK_PATH}a.vcf", "x", '"e1"')
		self.assertEqual(request.call_count, 2)
		self.sleep.assert_called_once()

	def test_put_not_retried_on_connection_error(self):
		boom = requests.ConnectionError("down")
		with patch.object(requests.Session, "request", autospec=True, side_effect=boom) as request:
			with self.assertRaises(CardDAVError):
				self.client.put(f"{BOOK_PATH}a.vcf", "x", '"e1"')
		self.assertEqual(request.call_count, 1)

	def test_put_not_retried_on_500_but_retried_on_503(self):
		with self.patched([FakeResponse("", 500)]) as request:
			with self.assertRaises(CardDAVError):
				self.client.put(f"{BOOK_PATH}a.vcf", "x", '"e1"')
		self.assertEqual(request.call_count, 1)
		with self.patched([FakeResponse("", 503), FakeResponse("", 204, {"ETag": '"e"'})]) as request:
			self.client.put(f"{BOOK_PATH}a.vcf", "x", '"e1"')
		self.assertEqual(request.call_count, 2)

	def test_old_delete_request_cannot_be_retried(self):
		with self.patched([]) as request:
			with self.assertRaisesRegex(CardDAVError, "unavailable"):
				self.client.request("DELETE", f"{BOOK_PATH}a.vcf")
			request.assert_not_called()

	def test_unconfigured_address_book_raises(self):
		self.client.address_book_url = ""
		for call in (
			lambda: self.client.sync("t"),
			lambda: self.client.multiget(["/a"]),
			lambda: self.client.put("/a", "x", None),
			lambda: self.client.delete("/a", None),
		):
			with self.assertRaisesRegex(CardDAVError, "not configured"):
				call()

	def test_discover_skips_generated_books_and_prefers_contacts_path(self):
		principal = entry("/", "<d:current-user-principal><d:href>/p/</d:href></d:current-user-principal>")
		home = entry("/p/", "<card:addressbook-home-set><d:href>/ab/</d:href></card:addressbook-home-set>")
		kind = "<d:resourcetype><card:addressbook/></d:resourcetype>"
		listing = multistatus(
			entry("/ab/z-server-generated--system/", f"<d:displayname>Contacts</d:displayname>{kind}"),
			entry("/ab/other/", f"<d:displayname>A</d:displayname>{kind}"),
			entry("/ab/contacts/", f"<d:displayname>B</d:displayname>{kind}"),
		)
		with self.patched([multistatus(principal), multistatus(home), listing]):
			self.assertEqual(self.client.discover_address_book(), "https://cloud.example.test/ab/contacts/")

	def test_auth_and_timeout(self):
		with self.patched([FakeResponse("", 204, {"ETag": '"e"'})]) as request:
			self.client.put(f"{BOOK_PATH}a.vcf", "x", '"e1"')
		self.assertEqual(self.client.session.auth, ("alice", PASSWORD))
		self.assertEqual(request.call_args.kwargs["timeout"], 30)

	def test_password_never_in_error(self):
		boom = requests.ConnectionError(f"https://alice:{PASSWORD}@cloud.example.test failed")
		with patch.object(requests.Session, "request", autospec=True, side_effect=boom):
			with self.assertRaises(CardDAVError) as ctx:
				self.client.put(f"{BOOK_PATH}a.vcf", "x", '"e"')
		self.assertNotIn(PASSWORD, str(ctx.exception))
		self.assertIsNone(ctx.exception.__cause__)
		with self.patched([FakeResponse(f"echo {PASSWORD}", 500)] * 3):
			with self.assertRaises(CardDAVError) as ctx:
				self.client.put(f"{BOOK_PATH}a.vcf", "x", '"e"')
		self.assertNotIn(PASSWORD, str(ctx.exception))

	def test_full_inventory_requires_one_valid_response_for_this_book(self):
		member = entry(BOOK_PATH + "one.vcf", '<d:getetag>"v"</d:getetag>')
		root = book("contacts", "Contacts")
		for roots in ((), (root, root), (root.replace(BOOK_PATH, BOOK_PATH + ";other"),),
				(root, root.replace(BOOK_PATH, BOOK.rstrip("/"))),
				(book("other", "Other"),), (gone(BOOK_PATH),), (entry(BOOK_PATH),),
				(root.replace("200 OK", "403 Denied"),), (root.replace(BOOK_PATH, BOOK_PATH + "?other"),)):
			with self.subTest(roots=roots), self.patched([multistatus(member, *roots)]):
				self.assertRaises(CardDAVError, self.client.list_all)
		with self.patched([multistatus(member, root)]):
			self.assertEqual(self.client.list_all(), ([(BOOK_PATH + "one.vcf", '"v"')], [], "", True))
		with self.patched([FakeResponse("", 409), multistatus(member)]):
			self.assertRaises(CardDAVError, self.client.sync, "stale")
		with self.patched([multistatus(member, token="next")]):
			self.assertEqual(self.client.sync("prior"), ([(BOOK_PATH + "one.vcf", '"v"')], [], "next", False))

	def test_full_book_rejects_contradictory_types_even_with_valid_members(self):
		calendar = '<other:calendar xmlns:other="urn:ietf:params:xml:ns:caldav"/>'
		member = entry(BOOK_PATH + "one.vcf", '<d:getetag>"v"</d:getetag>')
		for types in (
			calendar,
			"<d:collection/>" + calendar,
			calendar + "<card:addressbook/>",
			"<card:addressbook/><d:collection/>" + calendar,
			'<d:collection/><calendar xmlns="urn:ietf:params:xml:ns:caldav"/>',
			"<d:collection/><d:principal/>",
			"<card:addressbook/><d:principal/>",
			"<d:collection>" + calendar + "</d:collection>",
			"<d:collection/><d:collection/>",
			"<d:collection/>invalid",
		):
			root = entry(BOOK_PATH, f"<d:resourcetype>{types}</d:resourcetype><d:sync-token>next</d:sync-token>")
			for members in ((), (member,)):
				with self.subTest(types=types, members=len(members)), self.patched([multistatus(root, *members)]):
					self.assertRaises(CardDAVError, self.client.list_all)
		with self.patched([FakeResponse("", 409), multistatus(
				entry(BOOK_PATH, f"<d:resourcetype><d:collection/>{calendar}</d:resourcetype>"))]):
			self.assertRaises(CardDAVError, self.client.sync, "stale")

	def test_full_book_accepts_unambiguous_types_by_namespace(self):
		book_type = '<cal:addressbook xmlns:cal="urn:ietf:params:xml:ns:carddav"/>'
		collection = '<collection xmlns="DAV:"/>'
		path = BOOK_PATH + "one.vcf"
		for types in (collection, book_type, book_type + collection):
			root = entry(BOOK_PATH, f"<d:resourcetype>{types}</d:resourcetype>")
			with self.subTest(types=types), self.patched([multistatus(root)]):
				self.assertEqual(self.client.list_all(), ([], [], "", True))
			token = root.replace("</d:prop>", "<d:sync-token>book</d:sync-token></d:prop>")
			with self.patched([multistatus(entry(path, "<d:getetag>v</d:getetag>"), token)]) as request:
				self.assertEqual(self.client.list_all(), ([(path, "v")], [], "book", True))
				self.assertEqual(request.call_args.args[1:3], ("PROPFIND", BOOK))
				self.assertEqual(request.call_args.kwargs["headers"]["Depth"], "1")

	def test_partial_http_cannot_supply_a_multistatus(self):
		path = BOOK_PATH + "a.vcf"
		member = entry(path, "<d:getetag>v</d:getetag><card:address-data>"
			"BEGIN:VCARD&#13;&#10;END:VCARD&#13;&#10;</card:address-data>")
		for status, headers in (
			(206, {"Content-Range": "bytes 0-127/512"}), (206, {}), (200, {}), (204, {}),
			(207, {"content-range": "bytes 0-127/512"}),
			(207, {"Content-Type": "multipart/byteranges; boundary=part"}),
		):
			for operation, args, response in (
				(self.client.list_all, (), multistatus(book("contacts", "Contacts"))),
				(self.client.sync, ("prior",), multistatus(gone(path), token="next")),
				(self.client.multiget, ([path],), multistatus(member)),
			):
				response.status_code, response.headers = status, headers
				with self.subTest(status=status, headers=headers, operation=operation.__name__), self.patched([response]):
					self.assertRaises(CardDAVError, operation, *args)
		with self.patched([multistatus(member)]):
			self.assertEqual(self.client.multiget([path])[0][:2], (path, "v"))

	def test_partial_http_cannot_supply_card_data(self):
		for status, headers in ((206, {}), (207, {}), (200, {"Content-Range": "bytes 0-127/512"})):
			response = FakeResponse("BEGIN:VCARD\nEND:VCARD", status, {"ETag": "v", **headers})
			with self.subTest(status=status), self.patched([response]):
				self.assertRaises(CardDAVError, self.client.read_card, BOOK_PATH + "a.vcf")

	def test_partial_http_after_expired_token(self):
		root = book("contacts", "Contacts")
		partial = "<d:propstat><d:prop><d:sync-token/></d:prop><d:status>HTTP/1.1 206 Partial Content</d:status></d:propstat>"
		ranged = multistatus(root)
		ranged.headers["Content-Range"] = "bytes 0-127/512"
		for response in (ranged, multistatus(root.replace("</d:response>", partial + "</d:response>"))):
			with self.patched([FakeResponse("", 409), response]):
				self.assertRaises(CardDAVError, self.client.sync, "expired")

	def test_partial_inventory(self):
		path = BOOK_PATH + "a.vcf"
		valid = entry(path, '<d:getetag>"one"</d:getetag>')
		for parts in (
			(entry(path, "", "403 Forbidden"),), (entry(path),), (valid, valid),
			(valid, valid.replace("a.vcf", "%61.vcf")), (entry("", "<d:getetag>x</d:getetag>"),),
			(valid.replace("HTTP/1.1", "bad"),), (gone(path),),
			(valid.replace("</d:href>", "</d:href><d:href>b</d:href>"),),
			(entry(path, "<d:getetag>*</d:getetag>"),),
		):
			with self.subTest(parts=parts), self.patched([multistatus(book("contacts", "Contacts"), *parts)]):
				self.assertRaises(CardDAVError, self.client.list_all)
		for response in (FakeResponse("<bad/>"), multistatus(), FakeResponse("<broken")):
			with self.patched([response]):
				self.assertRaises(CardDAVError, self.client.list_all)

	def test_optional_and_empty(self):
		root = entry(BOOK_PATH, "<d:resourcetype><d:collection/></d:resourcetype>")
		optional = "<d:propstat><d:prop><d:sync-token/></d:prop><d:status>HTTP/1.1 404 Missing</d:status></d:propstat>"
		with self.patched([multistatus(root.replace("</d:response>", optional + "</d:response>"))]):
			self.assertEqual(self.client.list_all(), ([], [], "", True))
		card = entry(BOOK_PATH + "a.vcf", "<d:getetag>x</d:getetag>")
		with self.patched([multistatus(root, card.replace("</d:response>", optional + "</d:response>"))]):
			self.assertEqual(self.client.list_all(), ([(BOOK_PATH + "a.vcf", "x")], [], "", True))

	def test_empty_book_requires_a_valid_collection(self):
		root = entry(BOOK_PATH, "<d:resourcetype><d:collection/></d:resourcetype>")
		for invalid in (root.replace("d:collection", "d:principal"),
				root.replace(BOOK_PATH, BOOK_PATH + "extra/../")):
			with self.subTest(root=invalid), self.patched([multistatus(invalid)]):
				self.assertRaises(CardDAVError, self.client.list_all)

	def test_partial_delta_and_multiget(self):
		path = BOOK_PATH + "a.vcf"
		data = entry(path, "<d:getetag>x</d:getetag><card:address-data>BEGIN:VCARD\nFN:A\nEND:VCARD</card:address-data>")
		for parts in ((), (data, data), (entry(path),), (entry(path, "", "403 Denied"),)):
			with self.subTest(parts=parts), self.patched([multistatus(*parts)]):
				self.assertRaises(CardDAVError, self.client.multiget, [path])
			if parts:
				with self.subTest(delta=parts), self.patched([multistatus(*parts, token="next")]):
					self.assertRaises(CardDAVError, self.client.sync, "last")

	def test_bad_root_and_failed_required_property(self):
		root = entry(BOOK_PATH, "<d:resourcetype><d:collection/></d:resourcetype>")
		path = BOOK_PATH + "one.vcf"
		valid = entry(path, "<d:getetag>x</d:getetag>")
		for member in (valid.replace("d:response", "card:response"),
				valid.replace(">x<", ">x<d:bad/><"), valid.replace("one.vcf", "../contacts/one.vcf"),
				valid.replace("one.vcf", "x%2Fone.vcf"), valid.replace("one.vcf", "one%ZZ.vcf")):
			with self.subTest(member=member), self.patched([multistatus(root, member)]):
				self.assertRaises(CardDAVError, self.client.list_all)

	def test_delta_rejects_missing_token_and_mixed_deletion(self):
		path = BOOK_PATH + "a.vcf"
		for response in (multistatus(gone(path)),
				multistatus(gone(path), entry(path, "<d:getetag>x</d:getetag>"), token="next"),
				multistatus(gone(path).replace("404", "403"), token="next")):
			with self.patched([response]):
				self.assertRaises(CardDAVError, self.client.sync, "old")

	def test_missing_required_card_data_cannot_hide_a_partial_response(self):
		path = BOOK_PATH + "a.vcf"
		for data in ("", "not a card", "BEGIN:VCARD\nUID:one", "BEGIN:VCARD\nEND:VCARD\nBEGIN:VCARD\nEND:VCARD"):
			response = multistatus(entry(path, "<d:getetag>x</d:getetag><card:address-data>"
				+ data + "</card:address-data>"))
			with self.subTest(data=data), self.patched([response]):
				self.assertRaises(CardDAVError, self.client.multiget, [path])

	def test_malformed_scalar_cannot_authorise_a_deletion(self):
		path = BOOK_PATH + "a.vcf"
		for reply in (
			multistatus(gone(path).replace("</d:status>", "<d:error/></d:status>"), token="next"),
			multistatus(gone(path), token="next<d:error/>"),
			multistatus(gone(path.replace("a.vcf", "a%00.vcf")), token="next"),
			multistatus(gone(path.replace("a.vcf", "a%FF.vcf")), token="next"),
		):
			with self.subTest(reply=reply.content), self.patched([reply]):
				self.assertRaises(CardDAVError, self.client.sync, "old")
