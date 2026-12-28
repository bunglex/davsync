# Frappe as the contact master

For an existing contact PUT failure, see [safe update recovery](carddav-update-recovery.md).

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

Open **Review contact changes** on the account. It opens the CardDAV Contact Change
list in the DAV Sync module with the account and Pending filters. Address decisions can
differ within a proposal. Applying them also accepts other proposed contact fields.
If those other changes are unsuitable,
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
| Accept country label | Accept a change of UK postal wording for the same location. Keep its Address ID, fields and relationships. |
| Record move | Create a new Address and switch the selection only if the old location was selected. Preserve the former location and link. |
| Remove address | End this Contact’s current use of the location. Keep its history. Clear the selection if this was the selected Address. |
| Add address | Keep all current addresses and the existing selection. Select the new one only for a first address. |
| Keep locally | After a confirmed remote deletion, exclude the Contact and retain its identity without an actionable ETag. |
| Archive | After a confirmed remote deletion, archive the Contact in Frappe. |
| Restore and review | Reactivate the archived or excluded Contact. Review its incoming fields in a second step. |
| Keep inactive | Keep the link inactive and ignore this remote UID. The remote card remains in place. |
| Create separately | Import a potential duplicate as a distinct Contact. |
| Ignore | Skip that UID on subsequent imports for this account. |

### Reviewing Home, Business and Other together

DAVSync compares each address type on the last accepted card, the current Contact
and the incoming card. Home uses HOME, Business uses WORK and Other uses OTHER or
an untyped ADR. PREF does not identify a separate location. Reordering the entries
does not imply a move. For a new Contact with multiple locations, select the desired
correspondence address in Frappe. No order of preference is inferred.

For one change, use the action buttons directly. For example, when Home stays at
30 Test Road and Business at 50 Business Road is new, choose **Add address**.
Home keeps its ID and selection. Business is added once.

For several changes, open **Review addresses**. Choose one action per changed type.
You can correct Home, record a move for Business and remove Other together. The
dialog leaves each choice blank until you decide. Unchanged locations stay untouched.
Use **Keep Frappe** within the dialog for just that address type. The form's separate
**Keep Frappe** button keeps the entire local proposal. A kept local difference can
be sent later if push is enabled. Applying a review never writes to the DAV server.

A missing or empty ADR for an existing location requires an explicit removal decision.
A changed address can represent a correction, a move, or another place the person
still uses. **Add address** in this case keeps both places, which can exceed a provider's
capacity for one address per type. Check the provider before enabling export.

Repeated types, relabelled locations, conflicting local edits, incomplete addresses
and multiple possible targets can require manual reconciliation. A choice limited
to **Keep Frappe** does not authorise an automatic replacement. Correct the source
and sync again, or reconcile those addresses in Frappe before keeping local values.
Matching uses the complete location, including the second address line. An identical
location listed under multiple roles at first import is stored once. Its other labels
are retained on unrelated outgoing changes. Changes to those roles can require review.

The server recalculates the choices on approval, verifies account, Contact, revision,
local snapshot, remote UID, ETag and card contents, and checks each affected location.
It applies the entire set in one transaction. An invalid choice or protected correction
stops the set. Refresh a stale review and check all choices again. A changed remote
card requires a new pull. The resolved proposal stores the individual decisions.
For a batch, look for additional resolved **Address history** records containing the
original review ID and the typed links for each move or removal.

### Shared locations and move history

Use **Record move** when a person has changed location. The original Address keeps its
postal fields and all its Dynamic Links. The new Address links only to the moving Contact.
The resolved history records the Contact, previous and any new Address IDs, the original link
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

**Correct address** is blocked for shared and former locations, preferred addresses
and billing or shipping addresses. An imported WORK address stored as Office can
be corrected if private and unreserved. Office addresses stay enabled on a move
or removal. A selected location with a missing backlink must be reconciled in Frappe.
Outside the review policy, automatic import refuses a change that would overwrite
a shared address or disable a shared or selected location.

### Upgrading from e56305c

This update uses the existing history fields. It introduces no schema change, data
patch, reimport or automatic repair. Back up the site, pause sync, deploy the complete
revision, refresh the Desk scripts and site cache, restart web and worker processes
and reload the browser. Preserve the existing sync settings. Test first with outbound
contact sync disabled. Keep the original pending reviews. The form requests current
choices from their saved proposals when opened. Earlier code does not recognise
removal history, so keep sync paused during any rollback and restore matching data
and code together.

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
city and recognised country. If a legacy Address contains a default country in place of
an unrecognised value, an unrelated edit could overwrite the original. DAVSync blocks
a proposed replacement or removal of that address before reserving an update intent.
A local country selection alone cannot prove an intentional correction. Verify the country
in the remote address book, correct it there if needed, pull and review the result.
Other fields can still be sent when the original unrecognised address is unchanged.

DAVSync compares the accepted card, incoming card and local address using the same country
rules. It preserves a matching remote spelling or omission on export. If a push encounters
a new remote version differing only by omission or restoration of the default country, it
waits for the next pull before retrying the local edit. Other concurrent edits still require
review.

### A county or region previously entered as a country

Older imports can have a valid local Country and no region, while the accepted
card has the county in its country field. If the provider moves that unrecognised
text into the empty region and the corrected country resolves to the existing
Country link, reopen the pending review and choose **Correct address**. Check all
other proposed fields first. The usual checks for shared, historical and reserved
locations still apply at approval.

This option requires the same address type, street (including any second line),
city and non-empty postcode. A competing role at the same street, city and
postcode prevents this exception. The correction fills only the Address region
(State/County) and retains the country, Address ID, selection and links. It never
offers a move or an additional location on the strength of this match. The old
county text does not become a country alias.

Existing pending reviews use the updated rules when reopened. No reimport or
database migration is required for this fix. If the local snapshot or the remote
card has changed, review the refreshed proposal before proceeding.

### UK postal labels

England, Wales, Scotland and Northern Ireland resolve to United Kingdom when that
Country exists and the site has no more specific matching Country. The mapping is
independent of the default country. An unchanged address retains its provider spelling,
including case and spacing. The saved vCard retains the original label. There is no
migration, reimport or change to existing Address records.

An incoming England-to-Wales change requires review even though both use the same
Country link. If the same unique location is still linked, **Accept country label**
updates the accepted card without changing the shared location. For an actual change of
location use the usual **Record move** or **Correct address** review after checking
both addresses. An omitted country is never treated as an explicit nation.

A Frappe edit to an address labelled with a UK nation cannot establish which nation
applies at the new location. DAVSync stops that contact's update before PUT if the
location changes without a clear change to a different recognised country. This
includes local street corrections to those addresses. Make the address change in the
provider with the intended nation and pull it for review. Unrelated edits and normal
addresses labelled United Kingdom or GB follow the existing rules. This guard applies
to single-contact approvals as well as normal updates and creates no pending write.
See the [read-only export audit](contact-export-audit.md) before enabling push.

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
exclusion preserve remote cards. See [contact lifecycle](contact-lifecycle.md).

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

### Regression checks

Run the complete app suite against a disposable site with DAVSYNC_TEST_SERVER set
to a disposable Radicale server. It exercises the single addition and a subsequent
three-way set of decisions with outbound contact sync disabled. To run the JavaScript
tests from the app directory with a sibling Frappe checkout, use the following command.

```sh
FRAPPE_ROUTER=../frappe/frappe/public/js/frappe/router.js node --test davsync/tests/test_review_ui.cjs
```

The router test loads the specified router with a synthetic Desk session, verifies
the module URL, parses it as a list and checks both filters.
