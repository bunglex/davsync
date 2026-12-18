# Frappe as the contact master

## Enable on one address book

Back up the database and files before upgrading. Run the normal site migration on every site
with DAVSync installed. The migration adds CardDAV Account settings and the CardDAV Contact
Change DocType. It leaves the policy off and makes no repairs to existing contacts. Test first
on a separate site with a separate address book and synthetic contacts.

As a System Manager, open **CardDAV Account**, tick **Frappe is authoritative**, check the
automatic fields and save. Enable it before initial import for a new account. Use a provider
that supplies stable UIDs and ETags. Only cards in the configured address book can be imported.

New contacts import automatically. One active linked address is selected on a new Contact.
Multiple addresses require manual selection. In this mode company cards follow the contact
import path, bypassing custom company-card handlers. Check custom adapter behaviour before use.

## Incoming edits

By default, non-conflicting phone and email changes can be accepted automatically. Names,
company, title, birthday and the first postal address each have a separate opt-in setting.
A field group compares the incoming and current Frappe values with the last accepted card.
A local edit to a different group survives an automatic change. A change to the same group
with different values requires review. Reducing the number of emails or phones, clearing a
group, changing an existing address, notes and photos also require review. A replacement
email or phone with the same number of distinct entries can still qualify for automatic sync.
Repeated values after normalisation require review. An email change on a Contact linked
to a User or an incoming match with an existing User also requires review. Check the
User link before accepting an email change. A new card that matches a User goes to the
possible duplicate queue. Use one valid email address per entry.

A card moved within the same address book retains its identity by UID. If a batch returns
only some of the requested cards, DAVSync holds the sync token and retries the batch.
An outstanding review does not consume a place in the scheduled push batch.

Open **Review contact changes** on the account. A mixed proposal stays together. Accepting
an address decision also accepts the other proposed fields. If only some fields are suitable,
edit the Contact directly, then choose **Keep Frappe** after reviewing the refreshed values.
A change to the remote version requires another sync. Pending proposals block normal outgoing
writes for that contact. The latest pending proposal replaces the previous one for the same
account and UID. Resolved proposals retain personal data, the decision and the reviewer.
Restrict System Manager access and protect backups accordingly.

| Decision | Effect |
| --- | --- |
| Accept | Apply the proposed field groups. |
| Keep Frappe | Retain local fields and schedule the normal outgoing sync if push is enabled. The existing exporter preserves remote-only fields such as notes and photos. |
| Correct address | Fix a private location in place and keep its ID. Shared or historical locations require manual review. |
| Record move | Create and select a new Address. Preserve the old location and link. Disable it only when eligible and no longer in use. |
| Add address | Keep all current addresses and the existing selection. Select the new one only for a first address. |
| Keep locally | After a confirmed remote deletion, unlink and exclude the Contact from export. |
| Archive | After a confirmed remote deletion, archive the Contact in Frappe. |
| Restore and review | Reactivate the archived or excluded Contact. Review its incoming fields in a second step. |
| Keep inactive | Leave the local Contact inactive, unlink it and ignore this remote UID. The remote card remains in place. |
| Create separately | Import a potential duplicate as a distinct Contact. |
| Ignore | Skip that UID on subsequent imports for this account. |

### Shared locations and move history

Use **Record move** when a person has changed location. The original Address keeps its
postal fields and all its Dynamic Links. The new Address links only to the moving Contact.
The resolved review records the Contact, previous and new Address IDs, the original link
row, reviewer and decision time (last modification). Keep those reviews. Deleting one
can make a former address appear current again. Frappe also checks these new Link fields
during renames and deletions.

DAVSync treats that specific Contact link as historical, even when somebody else still
uses the Address. This applies to comparison, address selection, import, outbound vCards
and address update notifications. The next resident can move later. Once the last active
use ends in a reviewed move, a private Personal or Other address can be disabled.
There is no background cleanup when other applications remove their references.
Ordinary Frappe linked lists can still show the historical link. Use `Contact.address` for
the selection and `davsync.carddav.policy.active_addresses(contact_name)` for DAVSync's
current linked locations. A deliberately recreated link has a new row ID and is current.

At approval DAVSync locks and checks the address and its links again. It checks both
directions of Dynamic Links and searches stored Link fields targeting Address, including
Custom Fields, child tables and Singles. A Customer, Project or custom property record
can protect an Address without appearing in its Links table. Only the mover's own
`Contact.address` selection and its current Address link are exempt. An unselected
second contact's link still counts. Cancelled inbound records do not require an enabled
location, but still prevent correction. For other statuses DAVSync conservatively
keeps the location enabled. Ordinary comments, views, notifications and audit logs
do not establish occupancy. Unknown lookup errors stop approval. See
[extending DAVSync](extending.md) for external or unconventional references.

**Correct address** changes the location for every use of that ID. It is blocked for
a shared address or a previous location in move history. Billing, shipping, preferred
and business addresses always stay enabled on a reviewed move and cannot be corrected
here. **Add address** never edits an existing location. A different flat on the same
street and postcode can be added. An identical postal address with just a new label
requires manual reconciliation.

A move or correction needs one active linked Address and one incoming address. If there
are multiple current locations, use **Add address** for a genuine addition. Reconcile
ambiguous replacements, missing backlinks and stale selections in Frappe before using
**Keep Frappe**. Outside the review policy, automatic import refuses a change that
would overwrite a shared address or disable a shared or selected location. The card
remains unsynchronised for manual reconciliation.

### Upgrading from a6a4865

Back up the site and use a disposable site first. Pause sync during deployment, run
the normal site migration to add the move history fields, refresh the app assets and
restart the processes before resuming. Keep outbound contact sync off if it was off.
There is no automatic data repair or reimport. Earlier moves keep their existing
disabled Address and link. Check those links before manually enabling an earlier
location, since older decisions did not record the specific link ID. Rolling back to
code that ignores history can expose former addresses on outgoing cards.

### Postal countries and pending reviews

For a missing, empty or whitespace-only country, DAVSync uses **DAV Sync Settings → Default
Country**. Leaving that setting empty uses the system country. A recognised country name,
code or supported alias on the card takes precedence. For example, with a United Kingdom
default, a blank country and GB compare equally. Removing France still changes the address.

An unknown country stays unresolved. The original text remains in the saved vCard. On initial
import the Address country link stays empty if no valid country can be determined. Correct
address, Record move, Add address and automatic first-address acceptance require a street,
city and recognised country. If the country is invalid, correct it at the source and sync
again, or reconcile the address manually in Frappe before choosing **Keep Frappe**.

DAVSync compares the accepted card, incoming card and local address using the same country
rules. It preserves a matching remote spelling or omission on export. If a push encounters
a new remote version differing only by omission or restoration of the default country, it
waits for the next pull before retrying the local edit. Other concurrent edits still require
review.

### Earlier country fix (a3c677a to a6a4865)

The country fix alone required no schema migration. The shared address upgrade above does.

Confirm the effective default before deciding an older proposal. Older reviews can show a
blank country. A genuine move can be approved directly if the revision, local snapshot,
remote UID, ETag and card hash still match. The approval checks locked address records.
If the comparison has changed, reopen the refreshed review and check the remaining changes.
For an old proposal where only the default country disappeared, **Accept** on the refreshed
empty comparison updates the accepted card without creating or disabling an Address.
If the remote version changed, sync again before deciding.

Possible duplicates use email and adapter-linked name matching. There is no automatic merge
or interactive linking to an existing Contact. Manage ambiguous matches manually. Local archiving and
exclusion retain their normal outgoing deletion behaviour.

## Check for stale selections

Run this read-only query in a site console as an administrator. Keep the results private.

```python
frappe.db.sql("""
    SELECT c.name, c.address
    FROM `tabContact` c JOIN `tabAddress` a ON a.name = c.address
    WHERE a.disabled = 1 AND COALESCE(c.carddav_account, '') <> ''
""", as_dict=True)
```

Check each result against its linked active addresses and confirm the intended correspondence
address before changing the selected Address. A disabled record may contain useful history.

## Verify and roll back

On a test account, import one personal address, change its street number on the server and
sync. Check the old address stays selected until approval. Record a move and reload the
Contact. Confirm the new selection and disabled old private address. Repeat with another Contact
selecting the same Address without a backlink. Verify that correction is blocked, moving
keeps the old address enabled, and only the new address appears in the mover's vCard.
Check the previous and new IDs on the resolved review. Repeat with a blank country
using a correction and confirm the address ID remains. Try Add address on another card
and confirm both links stay active and the original selection remains. Verify omission
of just the default country creates no proposal. Run the DAVSync suite with
DAVSYNC_TEST_SERVER pointing at a disposable Radicale server to include the live protocol tests.

Resolve pending proposals before switching off the policy. Switching off restores default
sync behaviour for future changes. It does not undo decisions. To revert the whole release,
pause sync, preserve intervening edits and restore the matching application revision, site
database and files together. Reconcile remote changes separately before restarting sync.
