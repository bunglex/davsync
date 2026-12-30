import posixpath
import re
from time import sleep
from urllib.parse import unquote, urljoin, urlparse
from xml.etree.ElementTree import ParseError

import frappe
import requests
from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring
from frappe.utils.password import get_decrypted_password

DAVMAIL_GUARD = "X-DavSync-Update"
DAVMAIL_VERSION = "preserve-photo-v1"
TIMEOUT = 30
MAX_RESPONSE_BYTES = 20 * 1024 * 1024
CHUNK_BYTES = 64 * 1024
RETRY_BACKOFF = 2
MAX_RETRY_SLEEP = 30
MAX_ATTEMPTS = 3
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
RETRY_METHODS = frozenset({"PROPFIND", "REPORT", "DELETE"})
PUT_RETRY_STATUSES = frozenset({429, 503})
GENERATED_BOOK_MARKERS = ("z-server-generated", "z-app-generated")
INVALID_TOKEN_STATUSES = frozenset({403, 409})
PREFERRED_BOOK_NAMES = ("kontakte", "contacts")
MULTIGET_CHUNK = 50
XML_HEADERS = {"Content-Type": "application/xml; charset=utf-8"}
NS = {"d": "DAV:", "card": "urn:ietf:params:xml:ns:carddav", "cal": "urn:ietf:params:xml:ns:caldav"}
NS_DECLARATIONS = (
	'xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav" xmlns:cal="urn:ietf:params:xml:ns:caldav"'
)


def retry_delay(response, attempt):
	retry_after = response.headers.get("Retry-After") if response is not None else None
	try:
		delay = float(retry_after)
	except TypeError, ValueError:
		delay = RETRY_BACKOFF**attempt
	return min(max(delay, 0), MAX_RETRY_SLEEP)


class CardDAVError(Exception):
	pass


class ResourceNotFound(CardDAVError):
	"""HTTP 404. A gateway may have failed after applying a conditional write."""


class TransportError(CardDAVError):
	"""No reliable response to a DAV request."""


def check_validator(etag):
	# A wildcard or a list would authorize a different version. Keep the provider's
	# single opaque token intact, including quoting and case.
	if not etag or not re.fullmatch(r'(?:W/)?"[^"\r\n]+"|[^\s",*]+', etag):
		raise CardDAVError("Expected one explicit contact ETag")


class PreconditionFailed(CardDAVError):
	pass


class UnsafeURL(CardDAVError):
	pass


def origin(url):
	parsed = urlparse(url)
	return parsed.scheme.lower(), (parsed.hostname or "").lower(), parsed.port


def same_origin(url, base):
	return origin(url) == origin(base)


def clean_path(url):
	"""The decoded path, or None when it has dot segments or empty parts after decoding."""
	path = unquote(urlparse(url).path)
	normal = posixpath.normpath(path)
	if path.endswith("/"):
		normal += "/"
	return normal if normal == path and "//" not in path else None


def validate_href(href):
	"""Reject ambiguous input before urljoin can normalise it into a different resource."""
	if not href or re.search(r"%(?![0-9a-f]{2})|%2f|%5c|[\x00-\x20]", href, re.I):
		raise CardDAVError("Invalid DAV path")
	try:
		decoded = unquote(href, errors="strict")
		parsed = urlparse(href)
		if (re.search(r"[\x00-\x1f\x7f]", decoded) or parsed.username is not None
				or clean_path(href) is None or any(part in (".", "..") for part in parsed.path.split("/"))):
			raise CardDAVError("Invalid DAV path")
	except ValueError:
		raise CardDAVError("Invalid DAV path") from None


FORBIDDEN_IN_HREF = ("\\", ";", "%25")


def member_url(collection, href):
	"""The absolute URL of href when it names an object inside collection, else UnsafeURL."""
	if "#" in href or any(part in href.lower() for part in FORBIDDEN_IN_HREF):
		raise UnsafeURL(f"{href} is outside the collection")
	url = urljoin(collection, href)
	base, path = clean_path(collection), clean_path(url)
	try:
		inside = bool(base and path) and same_origin(url, collection)
	except ValueError:
		inside = False
	if not inside:
		raise UnsafeURL(f"{href} is outside the collection")
	base = base if base.endswith("/") else f"{base}/"
	if not path.startswith(base) or path.rstrip("/") == base.rstrip("/") or urlparse(url).query:
		raise UnsafeURL(f"{href} is outside the collection")
	return url


def member_key(collection, href):
	"""Use the decoded path for comparisons only. Keep the original href for DAV."""
	validate_href(href)
	path = clean_path(member_url(collection, href))
	if path.endswith("/") or "?" in href:
		raise CardDAVError("Invalid DAV member path")
	return path


def index_listing(key, changed, deleted=()):
	"""Validate the whole batch before inferring absence, including provider doubles."""
	listed, gone = {}, set()
	for href, etag in changed:
		path = key(href)
		check_validator(etag)
		if path in listed:
			raise CardDAVError("Duplicate DAV resource")
		listed[path] = (href, etag)
	for href in deleted:
		path = key(href)
		if path in listed or path in gone:
			raise CardDAVError("Ambiguous DAV deletion")
		gone.add(path)
	return listed, gone


def checked_downloads(key, expected, downloads):
	"""Match each request exactly once with its listed version, in any response order."""
	missing = dict(expected)
	result = []
	for href, etag, text in downloads:
		item = missing.pop(key(href), None)
		check_validator(etag)
		if not item or (item[1] is not None and item[1] != etag) or not text or not text.strip():
			raise CardDAVError("Inconsistent DAV download")
		result.append((item[0], etag, text))
	if missing:
		raise CardDAVError("Incomplete DAV download")
	return result


def qname(prefixed):
	prefix, name = prefixed.split(":")
	return f"{{{NS[prefix]}}}{name}"


def xml_body(inner):
	return f'<?xml version="1.0" encoding="utf-8"?>{inner}'.encode()


def escape(text):
	return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def require_complete_response(response, expected_status):
	"""A byte range can contain a well-formed but incomplete listing or card."""
	if response.status_code != expected_status:
		raise CardDAVError(f"Expected HTTP {expected_status}, received HTTP {response.status_code}")
	for name, value in response.headers.items():
		if name.lower() == "content-range" or (
			name.lower() == "content-type" and value.lstrip().lower().startswith("multipart/byteranges")
		):
			raise CardDAVError("Partial DAV response")


def parse_multistatus(response):
	require_complete_response(response, 207)
	try:
		root = fromstring(response.content)
	except ParseError, DefusedXmlException:
		raise CardDAVError("Server returned invalid XML") from None
	tokens = root.findall("d:sync-token", NS)
	if (root.tag != qname("d:multistatus") or len(tokens) > 1 or any(len(token) for token in tokens)
			or any(child.tag not in (qname("d:response"), qname("d:sync-token"),
				qname("d:responsedescription")) for child in root)):
		raise CardDAVError("Invalid DAV multistatus")
	entries = [parse_response(node) for node in root.findall("d:response", NS)]
	return entries, root.findtext("d:sync-token", "", NS).strip()


def response_status(node):
	status = node.findall("d:status", NS)
	if (len(status) != 1 or len(status[0])
			or not re.fullmatch(r"HTTP/\d+(?:\.\d+)? [1-5]\d\d(?: [^\r\n]*)?", status[0].text or "")):
		raise CardDAVError("Invalid DAV status")
	return status[0].text


def parse_response(node):
	props = {}
	hrefs = node.findall("d:href", NS)
	propstats = node.findall("d:propstat", NS)
	status = node.find("d:status", NS)
	if (len(hrefs) != 1 or not (hrefs[0].text or "").strip() or len(hrefs[0])
			or bool(propstats) == (status is not None)):
		raise CardDAVError("Incomplete DAV member")
	seen = set()
	for propstat in propstats:
		code = response_status(propstat).split()[1]
		if code == "206":
			raise CardDAVError("Partial DAV properties")
		if len(propstat.findall("d:prop", NS)) != 1:
			raise CardDAVError("Invalid DAV properties")
		for prop in propstat.findall("d:prop/*", NS):
			if prop.tag in seen:
				raise CardDAVError("Duplicate DAV property")
			seen.add(prop.tag)
			if prop.tag in (qname("d:getetag"), qname("d:sync-token")) and len(prop):
				raise CardDAVError("Malformed DAV property")
			if code == "200":
				props[prop.tag] = prop
	return {
		"href": hrefs[0].text.strip(),
		"status": response_status(node) if status is not None else "",
		"props": props,
	}


def prop_text(entry, name):
	node = entry["props"].get(qname(name))
	return (node.text or "").strip() if node is not None else ""


def prop_href(entry, name):
	node = entry["props"].get(qname(name))
	return (node.findtext("d:href", "", NS) or "").strip() if node is not None else ""


def is_collection(entry):
	resourcetype = entry["props"].get(qname("d:resourcetype"))
	return resourcetype is not None and len(resourcetype) > 0


def is_address_book(entry):
	resourcetype = entry["props"].get(qname("d:resourcetype"))
	return resourcetype is not None and resourcetype.find("card:addressbook", NS) is not None


def valid_collection_type(kind, expected):
	"""Only an unambiguous collection can establish absence on a full inventory."""
	if kind is None or not len(kind) or (kind.text or "").strip():
		return False
	# Some providers report only DAV:collection. Never let a generic marker
	# override another resource type, even with a usable sync token.
	allowed = {qname("d:collection"), qname(expected)}
	for marker in kind:
		if (marker.tag not in allowed or len(marker) or (marker.text or "").strip()
				or (marker.tail or "").strip()):
			return False
		allowed.remove(marker.tag)
	return True


class CardDAVClient:
	davmail = False
	guarded_member = None
	HOME_SET = "card:addressbook-home-set"
	MULTIGET = "card:addressbook-multiget"
	DATA = "card:address-data"
	MISSING = "Address book not configured"

	def __init__(self, account: str):
		values = frappe.get_doc("CardDAV Account", account)
		self.davmail = bool(values.get("davmail_graph"))
		self.server_url = values.server_url
		self.address_book_url = values.address_book_url or ""
		self.session = requests.Session()
		self.session.auth = (
			values.username,
			get_decrypted_password("CardDAV Account", account, "app_password"),
		)

	def collections(self):
		principal = self.propfind(self.server_url, "<d:current-user-principal/>")
		principal_href = next((prop_href(e, "d:current-user-principal") for e in principal), "")
		if not principal_href:
			raise CardDAVError("Server did not report a user principal")
		principal_url = self.on_server(urljoin(self.server_url, principal_href))
		home = self.propfind(principal_url, f"<{self.HOME_SET}/>")
		home_href = next((prop_href(e, self.HOME_SET) for e in home), "")
		if not home_href:
			raise CardDAVError("Server did not report a collection home")
		home_url = self.on_server(urljoin(principal_url, home_href))
		return home_url, self.propfind(home_url, "<d:displayname/><d:resourcetype/>", depth=1)

	def on_server(self, url):
		try:
			same = same_origin(url, self.server_url)
		except ValueError:
			same = False
		if not same:
			raise UnsafeURL("Server pointed to another host")
		return url

	def discover_address_book(self) -> str:
		home_url, entries = self.collections()
		books = [e for e in entries if is_address_book(e)]
		if not books:
			raise CardDAVError("No address book found")
		books = [b for b in books if not any(m in b["href"] for m in GENERATED_BOOK_MARKERS)]
		if not books:
			raise CardDAVError("No address book found")
		named = [b for b in books if prop_text(b, "d:displayname").lower() in PREFERRED_BOOK_NAMES]
		contacts = [b for b in books if b["href"].rstrip("/").endswith("/contacts")]
		return self.on_server(urljoin(home_url, (named or contacts or books)[0]["href"]))

	def sync(self, token: str | None) -> tuple[list[tuple[str, str]], list[str], str, bool]:
		self.require_book()
		if not token:
			return self.list_all()
		body = xml_body(
			f"<d:sync-collection {NS_DECLARATIONS}><d:sync-token>{escape(token)}</d:sync-token>"
			"<d:sync-level>1</d:sync-level><d:prop><d:getetag/></d:prop></d:sync-collection>"
		)
		response = self.request(
			"REPORT", self.collection_url(), headers=XML_HEADERS, data=body, allow=INVALID_TOKEN_STATUSES
		)
		if response.status_code in INVALID_TOKEN_STATUSES:
			return self.list_all()
		entries, new_token = parse_multistatus(response)
		if not new_token:
			raise CardDAVError("Missing incremental sync token")
		changed, deleted, _ = self.inventory(entries, incremental=True)
		return changed, deleted, new_token, False

	def member_key(self, href):
		return member_key(self.collection_url(), href)

	def inventory(self, entries, *, incremental=False, members_only=False):
		changed, deleted, seen = [], [], set()
		token = ""
		book = self.collection_url()
		full_book = not incremental and not members_only
		for entry in entries:
			href = entry["href"]
			url = urljoin(book, href)
			if full_book and same_origin(url, book) and clean_path(url) and (
					clean_path(url).rstrip("/") == clean_path(book).rstrip("/")):
				validate_href(href)
				kind = entry["props"].get(qname("d:resourcetype"))
				if (None in seen or entry["status"] or not valid_collection_type(kind, "card:addressbook")
						or "?" in href or "#" in href or any(part in href.lower() for part in FORBIDDEN_IN_HREF)):
					raise CardDAVError("Invalid address book response")
				seen.add(None)
				token = prop_text(entry, "d:sync-token")
				continue
			key = self.member_key(href)
			if key in seen or is_collection(entry):
				raise CardDAVError("Ambiguous DAV member")
			seen.add(key)
			if incremental and entry["status"] and entry["status"].split()[1] == "404":
				deleted.append(href)
				continue
			etag = prop_text(entry, "d:getetag")
			check_validator(etag)
			changed.append((href, etag))
		# Valid members alone cannot establish the scope of a depth-one PROPFIND.
		if full_book and None not in seen:
			raise CardDAVError("Missing address book response")
		return changed, deleted, token

	def list_all(self):
		self.require_book()
		entries = self.propfind(
			self.collection_url(), "<d:getetag/><d:resourcetype/><d:sync-token/>", depth=1
		)
		return (*self.inventory(entries), True)

	def multiget(self, hrefs: list[str]) -> list[tuple[str, str, str]]:
		self.require_book()
		hrefs = [h for h in hrefs if self.is_member(h)]
		results = []
		for start in range(0, len(hrefs), MULTIGET_CHUNK):
			chunk = hrefs[start : start + MULTIGET_CHUNK]
			body = xml_body(
				f"<{self.MULTIGET} {NS_DECLARATIONS}><d:prop><d:getetag/><{self.DATA}/></d:prop>"
				+ "".join(f"<d:href>{escape(h)}</d:href>" for h in chunk)
				+ f"</{self.MULTIGET}>"
			)
			response = self.request("REPORT", self.collection_url(), headers=XML_HEADERS, data=body)
			expected = {self.member_key(h): h for h in chunk}
			if len(expected) != len(chunk):
				raise CardDAVError("Duplicate multiget request")
			for entry in parse_multistatus(response)[0]:
				text = entry["props"].get(qname(self.DATA))
				href = expected.pop(self.member_key(entry["href"]), None)
				if not href or text is None or len(text) or not (text.text or "").strip():
					raise CardDAVError("Incomplete DAV download")
				if self.DATA == CardDAVClient.DATA:
					from davsync.carddav import vcard

					lines = vcard.card_lines(vcard.unfold(text.text))
					boundaries = [line.upper() for line in lines if line.upper().startswith(("BEGIN:", "END:"))]
					if (boundaries != ["BEGIN:VCARD", "END:VCARD"] or lines[0].upper() != boundaries[0]
							or lines[-1].upper() != boundaries[-1]):
						raise CardDAVError("Malformed contact download")
				etag = prop_text(entry, "d:getetag")
				check_validator(etag)
				results.append((href, etag, text.text))
			if expected:
				raise CardDAVError("Missing DAV member")
		return results

	def put(self, href: str, text: str, etag: str | None) -> str:
		return self.put_object(href, text, etag, "text/vcard; charset=utf-8")

	def read_update_target(self, href, uid, etag):
		"""Resolve a linked resource before PUT, never by constructing a path from its UID."""
		from davsync.carddav import vcard

		check_validator(etag)
		target = self.member(href)
		try:
			text, current = self.read_card(href)
		except ResourceNotFound:
			# Only a provider-listed copy of the accepted version is eligible.
			text, current = None, etag
		if text is not None and vcard.parse(text).uid != uid:
			raise CardDAVError("Remote contact UID mismatch")
		check_validator(current)
		listed, _, _, _ = self.list_all()
		exact = [(h, e) for h, e in listed if self.member(h) == target]
		if exact:
			if text is None or len(exact) != 1 or exact[0][1] != current:
				raise CardDAVError("Contact GET and address book listing disagree")
			return exact[0][0], current, text

		# An alias may be readable but unwritable. Require one listed target,
		# the accepted version and a fresh direct read before changing paths.
		candidates = [h for h, e in listed if e == etag]
		if current != etag or len(candidates) != 1:
			raise CardDAVError("Cannot uniquely locate the linked contact. Pull before retrying.")
		canonical = candidates[0]
		if sum(self.member(h) == self.member(canonical) for h, _ in listed) != 1:
			raise CardDAVError("Ambiguous contact location")
		data, version = self.read_card(canonical)
		if version != etag or vcard.parse(data).uid != uid:
			raise CardDAVError("Linked contact identity or version changed. Pull before retrying.")
		return canonical, version, data

	def reconcile_card(self, href):
		"""Resolve a written contact to its listed resource."""
		from davsync.carddav import vcard

		text, etag = self.read_card(href)
		card = vcard.parse(text)
		if not card.uid:
			raise CardDAVError("Written contact has no UID")

		listed, _, _, _ = self.list_all()
		target = self.member_key(href)
		exact = [
			(h, e) for h, e in listed
			if self.member_key(h) == target
		]

		if exact:
			if len(exact) != 1 or exact[0][1] != etag:
				raise CardDAVError("Written contact GET and listing disagree")
			return exact[0][0], etag, text

		candidates = [
			h for h, e in listed if e == etag
		]

		matches = []
		for remote_href, remote_etag, remote_text in self.multiget(candidates):
			if (
				remote_etag == etag
				and candidates.count(remote_href) == 1
				and vcard.parse(remote_text).uid == card.uid
			):
				matches.append(
					(remote_href, remote_etag, remote_text)
				)

		if len(matches) != 1:
			raise CardDAVError(
				"Written contact could not be uniquely reconciled"
			)

		return matches[0]

	def read_card(self, href):
		"""Retrieve a written vCard and its current ETag."""
		self.require_book()
		url = self.member(href)
		response = self.request(
			"GET",
			url,
			headers={"Accept": "text/vcard"},
		)
		require_complete_response(response, 200)
		etag = response.headers.get("ETag")
		if not etag:
			raise CardDAVError("Written contact has no ETag")
		self.guarded_member = None
		if response.headers.get(DAVMAIL_GUARD) == DAVMAIL_VERSION:
			self.davmail = True
			self.guarded_member = (url, etag)
		return response.content.decode("utf-8-sig"), etag

	def check_update_guard(self, href, etag):
		if self.davmail and self.guarded_member != (self.member(href), etag):
			raise CardDAVError("DavMail cannot guarantee photograph preservation. Update blocked.")

	def put_card(self, href, text, etag):
		"""Write a vCard and retain the server's resource location."""
		self.require_book()
		url = self.member(href)
		if etag is not None:
			check_validator(etag)
		headers = {"Content-Type": "text/vcard; charset=utf-8"}
		headers.update({"If-Match": etag} if etag else {"If-None-Match": "*"})
		if etag and self.davmail:
			self.check_update_guard(href, etag)
			self.guarded_member = None
			headers[DAVMAIL_GUARD] = DAVMAIL_VERSION
		response = self.request(
			"PUT", url, headers=headers, data=text.encode(), allow={412}, retry=False
		)
		if response.status_code == 412:
			raise PreconditionFailed(
				f"PUT {urlparse(url).path} precondition failed"
			)

		location = response.headers.get("Location")
		if location:
			self.member_key(location)
			location = self.member(urljoin(url, location))
		else:
			location = url

		return location, response.headers.get("ETag") or ""

	def put_object(self, href: str, text: str, etag: str | None, content_type: str) -> str:
		self.require_book()
		url = self.member(href)
		headers = {"Content-Type": content_type}
		headers.update({"If-Match": etag} if etag else {"If-None-Match": "*"})
		response = self.request("PUT", url, headers=headers, data=text.encode(), allow={412})
		if response.status_code == 412:
			raise PreconditionFailed(f"PUT {urlparse(url).path} precondition failed")
		new_etag = response.headers.get("ETag")
		if new_etag:
			return new_etag
		entries = self.propfind(url, "<d:getetag/>")
		return next((prop_text(e, "d:getetag") for e in entries), "")

	def delete(self, href: str, etag: str) -> None:
		self.require_book()
		if not etag:
			raise CardDAVError("Refusing to delete without an ETag")
		url = self.member(href)
		response = self.request("DELETE", url, headers={"If-Match": etag}, allow={404, 412})
		if response.status_code == 412:
			raise PreconditionFailed(f"DELETE {urlparse(url).path} precondition failed")

	def member(self, href):
		return member_url(self.collection_url(), href)

	def is_member(self, href):
		try:
			self.member(href)
		except UnsafeURL:
			frappe.log_error(title="DAV href outside the collection", message=href[:500])
			return False
		return True

	def propfind(self, url, props, depth=0):
		body = xml_body(f"<d:propfind {NS_DECLARATIONS}><d:prop>{props}</d:prop></d:propfind>")
		headers = {**XML_HEADERS, "Depth": str(depth)}
		return parse_multistatus(self.request("PROPFIND", url, headers=headers, data=body))[0]

	def collection_url(self):
		return self.address_book_url

	def require_book(self):
		if not self.collection_url():
			raise CardDAVError(self.MISSING)

	def absolute(self, href):
		return urljoin(self.collection_url() or self.server_url, href)

	def request(self, method, href, allow=(), retry=True, **kwargs):
		# CalDAV also uses this transport for explicitly authorised event changes.
		if method.upper() == "DELETE" and self.DATA == CardDAVClient.DATA:
			raise CardDAVError("Remote contact deletion is unavailable.")
		url = self.on_server(self.absolute(href))
		path = urlparse(url).path
		for attempt in range(1, MAX_ATTEMPTS + 1):
			response, error = self.send(method, url, path, **kwargs)
			status = response.status_code if response is not None else None
			if not retry or not self.should_retry(method, status) or attempt == MAX_ATTEMPTS:
				break
			sleep(retry_delay(response, attempt))
		if error:
			raise error from None
		if "davmail" in str(response.headers.get("Server", "")).lower():
			self.davmail = True
		if 300 <= status < 400:
			raise CardDAVError(f"{method} {path} was redirected; set the final URL instead")
		if status >= 400 and status not in allow:
			error_type = ResourceNotFound if status == 404 else CardDAVError
			raise error_type(f"{method} {path} failed with HTTP {status}")
		return response

	def send(self, method, url, path, **kwargs):
		try:
			response = self.session.request(
				method, url, timeout=TIMEOUT, allow_redirects=False, stream=True, **kwargs
			)
			read_capped(response)
			return response, None
		except requests.RequestException as exc:
			return None, TransportError(f"{method} {path} failed: {type(exc).__name__}")

	@staticmethod
	def should_retry(method, status):
		if method == "PUT":
			return status in PUT_RETRY_STATUSES
		if method in RETRY_METHODS:
			return status is None or status in RETRY_STATUSES
		return status == 429


def read_capped(response):
	chunks, size = [], 0
	for chunk in response.iter_content(CHUNK_BYTES):
		size += len(chunk)
		if size > MAX_RESPONSE_BYTES:
			response.close()
			raise CardDAVError("Server response is too large")
		chunks.append(chunk)
	response._content = b"".join(chunks)
	response._content_consumed = True
