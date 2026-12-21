// Run with node --test and FRAPPE_ROUTER pointing to Frappe's public/js/frappe/router.js.
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

function desk() {
	const handlers = {};
	const buttons = {};
	const calls = [];
	const $ = () => ({ on() {} });
	$.map = (values, fn) => values.map(fn).filter((value) => value != null);
	$.isArray = Array.isArray;
	$.isPlainObject = (arg) => arg && typeof arg === "object" && !Array.isArray(arg);
	const frappe = {
		provide() {},
		views: {},
		boot: { user: { can_read: ["CardDAV Contact Change"] }, module_sidebars: { "DAV Sync": {} } },
		model: { with_doctype: async () => {}, is_single: () => false },
		get_meta: () => ({}),
		utils: {
			make_event_emitter() {},
			to_title_case: (s) => s,
			escape_html: (s) => s.replaceAll("<", "&lt;"),
		},
		user: { has_role: () => true },
		after_ajax: (fn) => fn(),
		ui: {
			form: { on(name, events) { handlers[name] = events.refresh; } },
			Dialog: class {
				constructor(config) { frappe.dialog = config; }
				show() {}
				hide() {}
			},
		},
		confirm(text, fn) { frappe.confirmation = text; return fn(); },
		async call({ method, args }) {
			if (method.endsWith(".address_options")) return { message: { items: frappe.items } };
			calls.push(args);
			return { message: "Resolved" };
		},
	};
	const context = vm.createContext({
		frappe, $, URLSearchParams, setTimeout, localStorage: { getItem() {} },
		window: { addEventListener() {}, location: { search: "" } }, __: (x) => x,
	});
	const load = (path) => vm.runInContext(readFileSync(path, "utf8"), context);
	for (const name of ["carddav_account", "carddav_contact_change"]) {
		load(join(__dirname, "../dav_sync/doctype", name, name + ".js"));
	}
	const frm = {
		is_new: () => false,
		doc: {
			name: "Address book & A/B", frappe_authoritative: 1, status: "Pending",
			reason: "Update", modified: "revision", changes: '{"addresses":{}}',
		},
		add_custom_button(label, click) { buttons[label] = click; },
		async reload_doc() {},
	};
	return { frappe, frm, handlers, buttons, calls, load };
}

test("account opens the module list with separate pending and account filters", async () => {
	const { frappe, frm, handlers, buttons, load } = desk();
	const router = process.env.FRAPPE_ROUTER;
	let url;
	if (router) {
		load(router);
		frappe.router.setup();
		frappe.router.push_state = (path, query) => { url = path + query; };
	} else {
		frappe.set_route = (path) => { url = "/desk/" + path; };
	}
	handlers["CardDAV Account"](frm);
	await buttons["Review contact changes"]();
	const parsed = new URL(url, "https://example.test");
	assert.equal(parsed.pathname, "/desk/dav-sync/carddav-contact-change");
	assert.equal(frappe.route_options.account, frm.doc.name);
	assert.equal(frappe.route_options.status, "Pending");
	if (router) {
		assert.equal(parsed.searchParams.get("account"), frm.doc.name);
		assert.equal(parsed.searchParams.get("status"), "Pending");
		const result = await frappe.router.parse(parsed.pathname);
		assert.deepEqual([...result], ["List", "CardDAV Contact Change", "List"]);
	}
});

const addition = {
	slot: "work", state: "added", previous: [], incoming: [{ street: "50 Business <Road>" }],
	key: "work-key", actions: ["Keep Frappe", "Add address"],
};

test("unchanged Home plus new Business exposes Add without replacement buttons", async () => {
	const { frappe, frm, handlers, buttons, calls } = desk();
	frappe.items = [addition];
	await handlers["CardDAV Contact Change"](frm);
	assert.deepEqual(Object.keys(buttons), ["Keep Frappe", "Add address"]);
	buttons["Add address"]();
	assert.equal(calls[0].action, "Add address");
	assert.equal(calls[0].revision, "revision");
	assert.match(frappe.confirmation, /50 Business &lt;Road/);
});

test("mixed plan has one required choice per change and sends no postal values", async () => {
	const { frappe, frm, handlers, buttons, calls } = desk();
	frappe.items = [addition, {
		slot: "other", state: "removed", previous: [{ street: "Former" }], incoming: [],
		key: "other-key", actions: ["Keep Frappe", "Remove address"],
	}];
	await handlers["CardDAV Contact Change"](frm);
	buttons["Review addresses"]();
	const fields = frappe.dialog.fields.filter((f) => f.fieldtype === "Select");
	assert.equal(fields.length, 2);
	assert.ok(fields.every((f) => f.reqd && !f.options[0]));
	await frappe.dialog.primary_action({ choice_0: "Add address", choice_1: "Remove address" });
	assert.deepEqual(JSON.parse(calls[0].address_choices), {
		"work-key": "Add address", "other-key": "Remove address",
	});
});

test("country label review shows both nations without offering a move", async () => {
	const { frappe, frm, handlers, buttons, calls } = desk();
	frappe.items = [{
		slot: "home", state: "country label", previous: [{ country: "England" }],
		current: [{ country: "United Kingdom" }], incoming: [{ country: "Wales" }],
		key: "home-key", actions: ["Keep Frappe", "Accept country label"],
	}];
	await handlers["CardDAV Contact Change"](frm);
	assert.deepEqual(Object.keys(buttons), ["Keep Frappe", "Accept country label"]);
	buttons["Accept country label"]();
	assert.match(frappe.confirmation, /England.*United Kingdom.*Wales/);
	assert.equal(calls[0].action, "Accept country label");
});

test("a county moved from country to region offers only an in-place correction", async () => {
	const { frappe, frm, handlers, buttons, calls } = desk();
	frappe.items = [{
		slot: "home", state: "region correction", previous: [{ country: "Cheshire" }],
		current: [{ country: "United Kingdom" }], incoming: [{ region: "Cheshire", country: "United Kingdom" }],
		key: "home-key", actions: ["Keep Frappe", "Correct address"],
	}];
	await handlers["CardDAV Contact Change"](frm);
	assert.deepEqual(Object.keys(buttons), ["Keep Frappe", "Correct address"]);
	buttons["Correct address"]();
	assert.match(frappe.confirmation, /Cheshire, United Kingdom/);
	assert.equal(calls[0].action, "Correct address");
	assert.equal(calls[0].revision, frm.doc.modified);
});
