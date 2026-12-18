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
| Correct address | Update the same eligible address and select it. |
| Record move | Disable the previous eligible address, retain its link and select the new address. |
| Add address | Keep the old address active. Select the new one if it is the first address. |
| Keep locally | After a confirmed remote deletion, unlink and exclude the Contact from export. |
| Archive | After a confirmed remote deletion, archive the Contact in Frappe. |
| Restore and review | Reactivate the archived or excluded Contact. Review its incoming fields in a second step. |
| Keep inactive | Leave the local Contact inactive, unlink it and ignore this remote UID. The remote card remains in place. |
| Create separately | Import a potential duplicate as a distinct Contact. |
| Ignore | Skip that UID on subsequent imports for this account. |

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

### Upgrading from a3c677a

This country fix has no schema changes, data patches or asset changes. Back up the site,
deploy the revision to the bench and restart the web, worker and scheduler processes. Keep
the existing push setting. No reimport, review deletion or address backfill is required.

Confirm the effective default before deciding an older proposal. Older reviews can show a
blank country. A genuine move can be approved directly if the revision, local snapshot,
remote UID, ETag and card hash still match. The approval checks locked address records.
If the comparison has changed, reopen the refreshed review and check the remaining changes.
For an old proposal where only the default country disappeared, **Accept** on the refreshed
empty comparison updates the accepted card without creating or disabling an Address.
If the remote version changed, sync again before deciding.

Possible duplicates use email and adapter-linked name matching. There is no automatic merge
or interactive linking to an existing Contact. Manage ambiguous matches manually. Shared,
billing, shipping and multiple addresses can require manual reconciliation. Check any custom
references outside standard Dynamic Links before correcting an address. Local archiving and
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
Contact. Confirm the new selection and disabled old address. Repeat with a blank country
using a correction and confirm the address ID remains. Try Add address on another card
and confirm both links stay active and the original selection remains. Verify omission
of just the default country creates no proposal. Run the DAVSync suite with
DAVSYNC_TEST_SERVER pointing at a disposable Radicale server to include the live protocol tests.

Resolve pending proposals before switching off the policy. Switching off restores default
sync behaviour for future changes. It does not undo decisions. To revert the whole release,
pause sync, preserve intervening edits and restore the matching application revision, site
database and files together. Reconcile remote changes separately before restarting sync.
