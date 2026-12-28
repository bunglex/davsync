"""Plan address decisions against the accepted card and locked local locations."""

import json
from collections import Counter, defaultdict

import frappe
from frappe import _
from frappe.utils import cstr

from davsync.carddav import address_usage, policy, pull, push, vcard

KEEP = "Keep Frappe"
LABEL = "Accept country label"
ADD = "Add address"
CORRECT = "Correct address"
MOVE = "Record move"
REMOVE = "Remove address"
BATCH = "Review addresses"
REGION_CORRECTION = "region correction"


def slot(label):
	# Outlook Business uses WORK. Other can be an untyped ADR. PREF is not an identity.
	types = {part.strip().lower() for part in cstr(label).split(",")} - {"", "pref"}
	if not types:
		return "other"
	if len(types) == 1:
		kind = types.pop()
		if kind in ("work", "business"):
			return "work"
		if kind in ("home", "other"):
			return kind
	return None


def group(addresses):
	result = defaultdict(list)
	for address in addresses:
		result[slot(address.get("type"))].append(address)
	return result


def location(address):
	return pull.location_key(pull.address_fields(address))


def region_correction(old, new, target, base, incoming, active):
	"""A legacy default can mask a region mistakenly entered in the country field."""
	misplaced = cstr(old.get("country")).strip()
	if not misplaced or pull.country_for(misplaced) or cstr(old.get("region")).strip():
		return False
	if misplaced.casefold() != cstr(new.get("region")).strip().casefold():
		return False
	if any(old.get(k) != new.get(k) for k in ("type", "street", "city", "postcode")):
		return False
	# The resolved country must already be stored. Only the empty region can change.
	fields = pull.address_fields(new)
	if not fields["pincode"] or push.crm_fields(target) != {**fields, "state": None}:
		return False
	# Reject competing roles even if their region or country differs. This
	# shorter key can veto a correction but cannot establish a match by itself.
	key = pull.address_key(fields)
	return all(
		sum(pull.address_key(row) == key for row in rows) == 1
		for rows in (active, map(pull.address_fields, base), map(pull.address_fields, incoming))
	)


def plan(doc, incoming):
	"""Only propose a replacement when a single local row can be identified safely."""
	base = vcard.plain_card(vcard.parse(doc.carddav_raw)).addresses if doc.carddav_raw else []
	base = policy.comparable_addresses(base)
	before = group(base)
	original_counts = Counter(location(item) for item in base)
	after = group(policy.comparable_addresses(incoming))
	linked = [row for row in policy.address_versions(doc.name) if not row.disabled]
	active = [row for row in linked if row.address_type not in ("Billing", "Shipping")]
	if (doc.address and doc.address not in {row.name for row in linked}
			and not address_usage.commercial_preference(doc.address)):
		frappe.throw(_("Reconcile the selected address and its Contact link in Frappe first."))
	local = defaultdict(list)
	for row in active:
		local[slot(row.carddav_type or push.ADDRESS_LABELS.get(row.address_type))].append(row)
	occupied = {pull.location_key(row) for row in active}
	counts = Counter(location(item) for item in incoming)
	changes = []
	for kind in sorted(before.keys() | after.keys(), key=str):
		prior, proposed, rows = before[kind], after[kind], local[kind]
		if prior == proposed:
			continue
		old = prior[0] if len(prior) == 1 else None
		new = proposed[0] if len(proposed) == 1 else None
		target = rows[0] if len(rows) == 1 else None
		actions = [KEEP]
		state = "ambiguous"
		if kind and len(prior) <= 1 and len(proposed) <= 1:
			key = pull.location_key(target) if target else None
			# A location already present under a different label may be a reclassification.
			# Never convert it into a deletion plus a duplicate insertion.
			matched = target and old and location(old) == key and original_counts[key] == 1
			if new and target and location(new) == key and counts[key] == 1:
				# The same physical Address can have a more precise label in the vCard.
				# Review that label without duplicating or mutating a shared location.
				if not (
					matched
					and old["country"] != new["country"]
					and (pull.uk_nation(old["country"]) or pull.uk_nation(new["country"]))
				):
					continue
				state = "country label"
				actions.append(LABEL)
			elif not new and not rows:
				continue
			elif not new:
				if matched and not counts[key]:
					state = "removed"
					actions.append(REMOVE)
			elif (
				location(new) not in occupied and counts[location(new)] == 1 and policy.complete_address(new)
			):
				if not old and not rows:
					state = "added"
					actions.append(ADD)
				elif (
					old
					and target
					and not matched
					and region_correction(old, new, target, base, incoming, active)
				):
					# Never broaden the normal match for a move, addition or removal.
					state = REGION_CORRECTION
					actions.append(CORRECT)
				elif matched or (not old and target and target.name == doc.address):
					# A local selection made before the first remote ADR is an explicit conflict.
					state = "modified" if matched else "conflict"
					actions.append(ADD)
					if not counts[key]:
						actions.extend([CORRECT, MOVE])
				elif len(rows) > 1 and old and any(pull.location_key(r) == location(old) for r in rows):
					# Additional same-type local locations preclude replacing any one of them.
					actions.append(ADD)
		item = dict(
			slot=kind,
			state=state,
			previous=prior,
			current=[
				dict(
					street=", ".join(filter(None, [r.address_line1, r.address_line2])),
					city=r.city,
					region=r.state,
					country=r.country,
					postcode=r.pincode,
				)
				for r in rows
			],
			incoming=proposed,
			target=target.name if target else None,
			actions=actions,
		)
		item["key"] = policy.digest(json.dumps(item, sort_keys=True))
		changes.append(item)
	return changes


def decisions(doc, incoming, action, choices):
	items = plan(doc, incoming)
	if action == BATCH:
		try:
			selected = json.loads(choices or "")
		except ValueError:
			selected = None
		if not isinstance(selected, dict) or selected.keys() != {item["key"] for item in items}:
			frappe.throw(_("Review every changed address and reload if the proposal has changed."))
	elif len(items) == 1 and choices is None:
		selected = {items[0]["key"]: action}
	else:
		frappe.throw(_("Review each changed address separately."))
	for item in items:
		choice = selected[item["key"]]
		if choice not in item["actions"]:
			frappe.throw(_("Invalid or ambiguous address decision. Reload and review the changes."))
		item["decision"] = choice
	return items


def check_target(doc, item):
	old = frappe.get_doc("Address", item["target"], for_update=True)
	old.check_permission("write")
	correcting = item["decision"] == CORRECT
	link, protected = address_usage.inspect_links(old.name, "Contact", doc.name, moving=not correcting)
	if not link or old.disabled or old.address_type in ("Billing", "Shipping") or (
			"slot" in item and slot(old.carddav_type or push.ADDRESS_LABELS.get(old.address_type)) != item["slot"]):
		frappe.throw(_("The address links have changed. Reconcile them in Frappe first."))
	# An imported, private WORK entry is an Office address. Other business records,
	# preferred addresses and shared locations remain protected.
	private_work = (
		old.address_type == "Office"
		and slot(old.carddav_type) == "work"
		and not old.is_primary_address
		and not old.is_shipping_address
	)
	if correcting and (protected or (address_usage.reserved(old) and not private_work)):
		frappe.throw(_("This address is shared, historical or reserved. Manage it in Frappe."))
	return old, link, protected or address_usage.reserved(old)


def apply(doc, review, items):
	# Validate every target before the first edit. No client-supplied IDs or postal values.
	targets = {
		item["key"]: check_target(doc, item) for item in items if item["decision"] in (CORRECT, MOVE, REMOVE)
	}
	first = not doc.address and not policy.active_addresses(doc.name)
	added = []
	history = []
	for item in items:
		action = item["decision"]
		if action in (KEEP, LABEL):
			continue
		new = None
		if action != REMOVE:
			address = item["incoming"][0]
			fields = pull.address_fields(address)
			label = cstr(address.get("type"))
			if action == CORRECT:
				old = targets[item["key"]][0]
				if item["state"] == REGION_CORRECTION:
					old.state = fields["state"]
				else:
					old.update(fields)
					old.carddav_type = label
				old.save(ignore_permissions=True)
				continue
			new = pull.insert_address("Contact", doc.name, doc.full_name or doc.name, fields, label).name
			added.append(new)
			if action == ADD:
				continue
		old, link, protected = targets[item["key"]]
		if doc.address == old.name:
			doc.address = new
		if not protected:
			frappe.db.set_value("Address", old.name, "disabled", 1)
		history.append(
			dict(
				moved_contact=doc.name,
				previous_address=old.name,
				new_address=new,
				previous_link=link,
				decision=action,
			)
		)
	if first and len(added) == 1:
		doc.address = added[0]
	record_history(review, items, history)


def record_history(review, items, history):
	# Keep the original indexed history representation. Extra retirements each need
	# their own typed links so Frappe renames and subsequent occupancy checks work.
	data = json.loads(review.changes)
	data["address_decisions"] = items
	review.changes = json.dumps(data, ensure_ascii=False, indent=2).replace("<", "\\u003c")
	if len(items) == 1 and history:
		review.update(history[0])
	else:
		for entry in history:
			frappe.get_doc(
				dict(
					doctype=policy.REVIEW,
					account=review.account,
					contact_name=review.contact_name,
					reason="Address history",
					status="Resolved",
					reviewer=frappe.session.user,
					changes=json.dumps({"review": review.name}),
					**entry,
				)
			).insert(ignore_permissions=True)


def record_local_move(doc, previous, target):
	"""Retire an exact local association. No provider, incoming card or remote decision."""
	from davsync.guard import CONTACT_FIELDS

	doc.check_permission("write")
	target.check_permission("write")
	if (any(doc.get(k) for k in CONTACT_FIELDS) or frappe.db.exists(policy.ACCOUNT, {"enabled": 1})
			or target.name == previous or target.disabled
			or target.name not in address_usage.linked_addresses("Contact", doc.name, lock=True)):
		frappe.throw(_("Review address changes and synchronisation first."))
	old, link, _protected = check_target(doc, {"target": previous, "decision": MOVE,
		"slot": slot(target.carddav_type or push.ADDRESS_LABELS.get(target.address_type))})
	if old.address_type != target.address_type or old.address_type not in ("Personal", "Office", "Other"):
		frappe.throw(_("Choose a replacement of the same type."))
	# Reuse the indexed retirement fields. Leave the old Address, every child
	# identity and all provider fields alone, even for the final resident.
	frappe.get_doc(dict(
		doctype=policy.REVIEW, reason="Local move", status="Resolved", decision=MOVE,
		contact_name=doc.name, moved_contact=doc.name, previous_address=old.name,
		previous_link=link, new_address=target.name, reviewer=frappe.session.user,
		changes=json.dumps({"source": "Local", "previous_preference": doc.address == old.name}),
	)).insert(ignore_permissions=True)
