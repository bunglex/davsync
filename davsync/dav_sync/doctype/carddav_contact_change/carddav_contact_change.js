frappe.ui.form.on("CardDAV Contact Change", {
	refresh(frm) {
		if (frm.doc.status !== "Pending" || !frappe.user.has_role("System Manager")) return;
		const choices = {
			"Inactive contact": ["Restore and review", "Keep inactive"],
			"Possible duplicate": ["Create separately", "Ignore"],
			"Remote deletion": ["Keep locally", "Archive"],
		};
		const actions = choices[frm.doc.reason] || ["Accept", "Keep Frappe"];
		const addresses = JSON.parse(frm.doc.changes).addresses;
		if (addresses) {
			actions.splice(actions.indexOf("Accept"), 1);
			if (addresses.incoming.length === 1 && addresses.frappe.length <= 1) {
				if (addresses.frappe.length) actions.push("Correct address", "Record move");
				actions.push("Add address");
			}
		}
		for (const action of actions) {
			frm.add_custom_button(__(action), () => {
				frappe.confirm(__("Apply {0} to this whole proposal? Address decisions also accept other incoming changes.", [__(action)]), async () => {
					const result = await frappe.call({
						method: "davsync.carddav.policy.decide",
						args: { change: frm.doc.name, action, revision: frm.doc.modified },
						freeze: true,
					});
					await frm.reload_doc();
					if (result.message === "restored") {
						frappe.show_alert(__("Contact restored. Review the proposed changes before synchronising."));
					} else if (result.message === "refresh") {
						frappe.msgprint(__("Local details changed. Check the refreshed values before deciding."));
					}
				});
			});
		}
	},
});
