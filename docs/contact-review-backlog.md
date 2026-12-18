# Contact review follow-up

These items remain open and are outside the country fix.

- Show human-readable comparisons of current and proposed contact details in place of raw JSON.
- Indicate pending reviews on the Contact form and in the Contact list.
- Show an outstanding review count and notify reviewers when action is needed.
- Investigate circular deletion dependencies between Contact and Address in standard Frappe.
  Reproduce with a synthetic Contact, its selected Address and the Address link back to the
  Contact. Document the behaviour before proposing changes to deletion or link handling.
