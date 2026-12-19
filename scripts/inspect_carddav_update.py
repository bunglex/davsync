"""Read-only inspection of one linked contact. Run with the bench Python from sites/."""

import argparse

import frappe

from davsync.carddav import address_review, policy, push, vcard, write_intent
from davsync.carddav.client import CardDAVClient, CardDAVError


class Inspector(CardDAVClient):
	def request(self, method, *args, **kwargs):
		if method not in ("GET", "PROPFIND"):
			raise CardDAVError("Only GET and PROPFIND are permitted")
		return super().request(method, *args, **kwargs)


def inspect(account, contact, home=None, work=None):
	settings = frappe.get_doc(policy.ACCOUNT, account)
	print("Account push enabled =", bool(settings.push_enabled))
	intents = frappe.get_all(
		write_intent.DOCTYPE,
		filters={"account": account, "status": ["in", ["Pending", "Uncertain"]]},
		fields=["contact_name", "status"],
	)
	updates = frappe.get_all("CardDAV Update Intent", filters={"account": account}, pluck="contact_name")
	print("Unresolved account intents =", len(intents) + len(updates))
	print("Unresolved update for this contact =", contact in updates)
	print("Unresolved contact intents =", [row.status for row in intents if row.contact_name == contact])
	if settings.push_enabled or not settings.enabled or not settings.address_book_url or intents:
		raise SystemExit("STOP. Check the account and any unresolved creations before continuing.")

	doc = frappe.get_doc("Contact", contact)
	if (
		doc.carddav_account != account
		or not doc.carddav_href
		or not doc.carddav_uid
		or not doc.carddav_raw
		or not doc.carddav_etag
		or doc.archived
		or doc.exclude_from_address_book
		or not push.is_visible(doc, settings.owner_user)
	):
		raise SystemExit("STOP. Expected one active, visible, fully linked contact.")
	held = policy.held(account, doc.name)
	print("Pending review =", held)
	client = Inspector(account)
	with push.country_cache():
		sent = vcard.render(push.card_from_contact(doc), doc.carddav_raw)
		local = push.verified_card(sent, doc.carddav_uid)
		href, etag, text = client.read_update_target(doc.carddav_href, doc.carddav_uid, doc.carddav_etag)
		remote = push.verified_card(text, doc.carddav_uid)
		push.check_location(account, doc, href)
		print("UID and listed ETag verified =", True)
		print("DavMail detected or required =", client.davmail)
		if client.davmail:
			print("Photo protection advertised =", client.guarded_member == (client.member(href), etag))
		print("Listed href unchanged =", href == doc.carddav_href)
		print("Remote ETag unchanged =", etag == doc.carddav_etag)
		print("Remote matches accepted card =", push.same_update(doc.carddav_raw, remote.raw))
		print("Remote matches proposed card =", push.same_update(sent, remote.raw))
		for label, card in (("Local", local), ("Remote", remote)):
			slots = address_review.group(policy.comparable_addresses(card.addresses))
			print(
				label,
				"Home / Business / remaining counts =",
				len(slots["home"]),
				len(slots["work"]),
				sum(len(values) for role, values in slots.items() if role not in ("home", "work")),
			)
			for role, street in (("home", home), ("work", work)):
				if street:
					print(
						label,
						role,
						"matches expected street =",
						[a["street"] for a in slots[role]] == [street],
					)
	if held:
		raise SystemExit("STOP. Inspect the pending review before proceeding.")


def main():
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument("site")
	parser.add_argument("account")
	parser.add_argument("contact")
	parser.add_argument("--home")
	parser.add_argument("--work")
	args = parser.parse_args()
	frappe.init(site=args.site)
	try:
		frappe.connect()
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.db.begin(read_only=True)
		try:
			inspect(args.account, args.contact, args.home, args.work)
		except Exception as exc:
			# Never print the URL, provider response, UID, ETag, credentials or card.
			raise SystemExit(f"STOP. Read-only verification failed ({type(exc).__name__}).") from None
		finally:
			frappe.db.rollback()
	finally:
		frappe.destroy()


if __name__ == "__main__":
	main()
