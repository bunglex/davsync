"""Compare local exports with accepted cards. No DAV access, names or field values."""

import argparse
import json
from collections import Counter
from pathlib import Path

import frappe

from davsync.carddav import address_review, address_usage, policy, push, vcard


def differences(before, after):
	"""Return static categories only. A contact may be counted in several categories."""
	old = policy.values(before, resolve_countries=False)
	new = policy.values(after, resolve_countries=False)
	flags = {field for field in old if old[field] != new[field]}
	if "names" in flags:
		for field in ("given", "family", "prefix", "suffix", "fn"):
			if getattr(before, field) != getattr(after, field):
				flags.add("name_" + field)
	for field, key in (("phones", push.phone_key), ("emails", push.email_key)):
		if field not in flags:
			continue
		if len(old[field]) > len(new[field]):
			flags.add("fewer_" + field)
		original = {key(v) for v, _ in old[field]}
		proposed = {key(v) for v, _ in new[field]}
		if original - proposed:
			flags.add("missing_distinct_" + field)
		if proposed - original:
			flags.add("added_distinct_" + field)
	if "addresses" in flags:
		flags.update(push.country_holds(before.addresses, after.addresses))
		left, right = address_review.group(old["addresses"]), address_review.group(new["addresses"])
		if len(old["addresses"]) > len(new["addresses"]):
			flags.add("fewer_addresses")
		if policy.comparable_addresses(old["addresses"]) == policy.comparable_addresses(new["addresses"]):
			flags.add("address_equivalent_after_country_resolution")
		for role in left.keys() | right.keys():
			if len(left[role]) != 1 or len(right[role]) != 1 or role is None:
				if left[role] != right[role]:
					flags.add("address_unmatched_or_ambiguous_role")
				continue
			for component in (*vcard.ADR_KEYS, "type"):
				if left[role][0][component] != right[role][0][component]:
					flags.add("address_" + component)
	return flags or {"wire_only"}


def address_context(doc):
	"""Context for differences only. A former link can still point at a shared active address."""
	links = frappe.db.get_values(
		"Dynamic Link",
		dict(parenttype="Address", parentfield="links", link_doctype="Contact", link_name=doc.name),
		address_usage.LINK_FIELDS,
		as_dict=True,
	)
	history = address_usage.former_links(links)
	if history:
		yield "address_diff_with_history"
	current = [link.parent for link in links if link.name not in history]
	active = (
		frappe.get_all("Address", filters={"name": ["in", current], "disabled": 0}, pluck="name")
		if current
		else []
	)
	if len(set(current)) > len(active):
		yield "address_diff_with_disabled_or_missing_link_target"
	if not active:
		yield "address_diff_without_active_link"
	if doc.address and doc.address not in active:
		yield "address_diff_with_inactive_selection"


def audit(account):
	settings = frappe.db.get_value(
		policy.ACCOUNT, account, ["name", "enabled", "frappe_authoritative", "push_enabled"], as_dict=True
	)
	if (
		not settings
		or settings.name != account
		or not settings.enabled
		or not settings.frappe_authoritative
		or settings.push_enabled != 0
	):
		raise SystemExit("STOP. Require an enabled authoritative account with push disabled.")
	names = frappe.get_all("Contact", filters={"carddav_account": account}, pluck="name", order_by="name")
	counts = Counter(linked=len(names), matching=0, differing=0)
	with push.country_cache():
		for name in names:
			doc = frappe.get_doc("Contact", name)
			if doc.carddav_account != account or not all(
				(doc.carddav_uid, doc.carddav_raw, doc.carddav_etag, doc.carddav_href)
			):
				raise SystemExit("STOP. Incomplete or inconsistent link.")
			before = push.verified_card(doc.carddav_raw, doc.carddav_uid)
			text = vcard.render(push.card_from_contact(doc), doc.carddav_raw)
			if push.same_card(text, doc.carddav_raw):
				counts["matching"] += 1
				continue
			after = push.verified_card(text, doc.carddav_uid)
			counts["differing"] += 1
			flags = differences(before, after)
			if "addresses" in flags:
				flags.update(address_context(doc))
			counts.update(flags)
	return counts


def main():
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument("site")
	parser.add_argument("account")
	args = parser.parse_args()
	if Path(push.__file__).resolve() != Path(__file__).resolve().parents[1] / "davsync/carddav/push.py":
		raise SystemExit("STOP. Imported DavSync does not match the audit source tree.")
	try:
		frappe.init(site=args.site)
		try:
			frappe.connect()
			frappe.db.rollback()
			frappe.db.begin(read_only=True)
			try:
				counts = audit(args.account)
			finally:
				frappe.db.rollback()
		finally:
			frappe.destroy()
	except Exception as exc:
		raise SystemExit(f"STOP. Export audit failed ({type(exc).__name__}).") from None
	print(json.dumps(counts, sort_keys=True))


if __name__ == "__main__":
	main()
