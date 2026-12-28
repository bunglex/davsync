"""Distinguish a physical Address from its current and former Contact links."""

import frappe
from frappe.model.dynamic_links import get_dynamic_links
from frappe.model.rename_doc import get_link_fields

from davsync.carddav.adapter import get_adapter

REVIEW = "CardDAV Contact Change"
# These are observations, not consumers of a location. Do not use ignore_links_on_delete:
# apps may permit deletion for real business relationships.
AUDIT = {"Activity Log", "View Log", "Comment", "Notification Log", "Permission Log", "Version"}


def former_links(links, *, lock=False):
	"""Only retire the exact relationship. A row can be edited to point to another party."""
	contacts = {
		link.name: (link.parent, link.link_name)
		for link in links
		if link.parentfield == "links" and link.link_doctype == "Contact"
	}
	if not contacts:
		return set()
	moves = frappe.db.get_values(
		REVIEW,
		{
			"previous_link": ["in", list(contacts)],
			"status": "Resolved",
			"decision": ["in", ["Record move", "Remove address"]],
		},
		["previous_link", "previous_address", "moved_contact"],
		as_dict=True,
		for_update=lock,
	)
	return {
		move.previous_link
		for move in moves
		if contacts.get(move.previous_link) == (move.previous_address, move.moved_contact)
	}


LINK_FIELDS = ["name", "parent", "parentfield", "link_doctype", "link_name"]


def linked_addresses(doctype, name, *, lock=False):
	links = frappe.db.get_values(
		"Dynamic Link",
		dict(parenttype="Address", parentfield="links", link_doctype=doctype, link_name=name),
		LINK_FIELDS,
		as_dict=True,
		for_update=lock,
	)
	history = former_links(links, lock=lock)
	return [link.parent for link in links if link.name not in history]


def referenced(address, moving_contact=None, *, correcting=False):
	"""Probe persisted inbound references without user permission filters or cached target lists."""
	for field in get_link_fields("Address"):
		# Removing a custom DocType can leave orphan Custom Field metadata. Only
		# skip a confirmed absent owner. Errors reading existing records must abort.
		if field.get("issingle") is None and not frappe.db.exists("DocType", field.parent):
			continue
		if field.parent == REVIEW and field.fieldname in ("previous_address", "new_address"):
			continue
		filters = {field.fieldname: address}
		if moving_contact and (field.parent, field.fieldname) == ("Contact", "address"):
			filters["name"] = ["!=", moving_contact]
		if in_use(field.parent, filters, correcting):
			return True

	for field in get_dynamic_links():
		if field.parent in AUDIT:
			continue
		meta = frappe.get_meta(field.parent)
		df = meta.get_field(field.fieldname)
		if meta.is_virtual or df.is_virtual:
			continue
		if in_use(field.parent, {df.options: "Address", df.fieldname: address}, correcting):
			return True

	return get_adapter().address_in_use(address)


def in_use(doctype, filters, correcting):
	if frappe.get_meta(doctype).issingle:
		values = frappe.db.get_singles_dict(doctype, for_update=True)
		return all(values.get(key) == value for key, value in filters.items())
	# A cancelled document no longer needs an enabled address, but still references its contents.
	if not correcting:
		filters["docstatus"] = ["!=", 2]
	return bool(frappe.db.get_value(doctype, filters, "name", order_by=None, for_update=True))


def reserved(address):
	return (
		address.address_type not in ("Personal", "Other")
		or address.is_primary_address
		or address.is_shipping_address
	)


def inspect_links(address, doctype, name, *, moving=False):
	"""Return the owner's link and whether the address must be preserved unchanged."""
	links = frappe.db.get_values(
		"Dynamic Link",
		dict(parenttype="Address", parent=address),
		LINK_FIELDS,
		as_dict=True,
		for_update=True,
	)
	history = former_links(links, lock=True)
	current = [link for link in links if link.name not in history]
	own = [
		link.name
		for link in current
		if (link.parentfield, link.link_doctype, link.link_name) == ("links", doctype, name)
	]
	if len(own) != 1:
		return None, True
	if len(current) > 1 or (history and not moving):
		return own[0], True
	if not moving and frappe.db.get_value(REVIEW, {"previous_address": address}, for_update=True):
		return own[0], True
	contact = name if doctype == "Contact" else None
	return own[0], referenced(address, contact, correcting=not moving)


def commercial_preference(name):
	"""Commercial preferences are not evidence of a personal ADR role."""
	return bool(name and frappe.db.get_value("Address", {
		"name": name, "disabled": 0, "address_type": "Billing",
	}, for_update=True))
