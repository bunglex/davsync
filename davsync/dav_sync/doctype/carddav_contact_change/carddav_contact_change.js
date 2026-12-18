function address_summary(item) {
	const slot = { home: __("Home"), work: __("Business"), other: __("Other") }[item.slot];
	const format = (addresses) =>
		addresses.map((a) => [a.street, a.city, a.region, a.postcode, a.country].filter(Boolean).join(", "))
			.join(" / ") || __("None");
	const description = [
		__("Previous") + " — " + format(item.previous),
		__("Incoming") + " — " + format(item.incoming),
	];
	if (item.current && format(item.current) !== format(item.previous)) {
		description.splice(1, 0, __("Frappe") + " — " + format(item.current));
	}
	if (item.target) description.push(__("Current Address ID") + " — " + item.target);
	if (item.state === "ambiguous") {
		description.push(__("Check the address types and location in Frappe before replacing anything."));
	}
	return {
		label: (slot || __("Other label")) + " — " + __(item.state),
		description: description.map((line) => frappe.utils.escape_html(line)).join("<br>"),
	};
}

function review_addresses(items, submit) {
	const dialog = new frappe.ui.Dialog({
		title: __("Review addresses"),
		fields: [
			...items.map((item, index) => ({
				...address_summary(item),
				fieldtype: "Select",
				fieldname: "choice_" + index,
				options: ["", ...item.actions],
				reqd: 1,
			})),
			{
				fieldtype: "HTML",
				options: __("Applying these choices also accepts other proposed contact fields. Removing an address retains its history and clears the selection if it was selected."),
			},
		],
		primary_action_label: __("Apply decisions"),
		async primary_action(values) {
			const choices = {};
			items.forEach((item, index) => (choices[item.key] = values["choice_" + index]));
			await submit("Review addresses", choices);
			dialog.hide();
		},
	});
	dialog.show();
}

frappe.ui.form.on("CardDAV Contact Change", {
	async refresh(frm) {
		if (frm.doc.status !== "Pending" || !frappe.user.has_role("System Manager")) return;
		const request = { change: frm.doc.name, revision: frm.doc.modified };
		async function submit(action, choices) {
			const args = { ...request, action };
			if (choices) args.address_choices = JSON.stringify(choices);
			const result = await frappe.call({ method: "davsync.carddav.policy.decide", args, freeze: true });
			await frm.reload_doc();
			if (result.message === "restored") {
				frappe.show_alert(__("Contact restored. Review the proposed changes before synchronising."));
			} else if (result.message === "refresh") {
				frappe.msgprint(__("Local details changed. Check the refreshed values before deciding."));
			}
		}
		function button(action, item) {
			frm.add_custom_button(__(action), () => {
				let message = __("Apply {0} to this whole proposal?", [__(action)]);
				if (item) {
					const summary = address_summary(item);
					message += "<br><br>" + summary.label + "<br>" + summary.description + "<br><br>" +
						__("This also accepts other proposed contact fields.");
					if (action === "Remove address") {
						message += " " + __("The address remains in history. Its selection will be cleared if selected.");
					}
				}
				frappe.confirm(message, () => submit(action));
			});
		}

		const special = {
			"Inactive contact": ["Restore and review", "Keep inactive"],
			"Possible duplicate": ["Create separately", "Ignore"],
			"Remote deletion": ["Keep locally", "Archive"],
		}[frm.doc.reason];
		if (special) {
			special.forEach((action) => button(action));
			return;
		}
		button("Keep Frappe");
		if (!JSON.parse(frm.doc.changes).addresses) {
			button("Accept");
			return;
		}
		const { message } = await frappe.call({
			method: "davsync.carddav.policy.address_options",
			args: request,
		});
		if (frm.doc.name !== request.change || frm.doc.modified !== request.revision) return;
		if (message.stale) {
			frm.add_custom_button(__("Refresh review"), () => submit("Refresh review"));
			return;
		}
		const items = message.items;
		if (items.length === 1 && items[0].actions.length > 1) {
			items[0].actions.filter((action) => action !== "Keep Frappe")
				.forEach((action) => button(action, items[0]));
		} else if (items.length) {
			frm.add_custom_button(__("Review addresses"), () => review_addresses(items, submit));
		} else {
			frm.add_custom_button(__("Accept matching addresses"), () =>
				frappe.confirm(__("The addresses already match. Accept other proposed fields too?"),
					() => submit("Review addresses", {}))
			);
		}
	},
});
