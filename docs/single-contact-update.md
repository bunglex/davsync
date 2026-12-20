# Approve one existing CardDAV contact update

Use `bench --site SITE davsync-push-one --account ACCOUNT --contact CONTACT`
from the bench as a trusted site operator. The default is a read-only preview.
Supply the exact internal document names, including case. The command requires
one site, an enabled Frappe-authoritative account with **Push disabled**, an
active visible Contact with a complete link and no outstanding write or relevant
review. It never switches on push, enqueues a job, imports a contact, creates a
card, deletes a card or follows a changed link to write it.

A preview checks the accepted card against the GET and listing and reports
changed field groups without printing the vCard. Review the intended edit
independently. Adding `--approve CODE` authorises one conditional PUT of that
proposal. The code binds the site, account, destination, gateway protection,
Contact, UID, href, ETag, accepted card, optional street condition and proposed
card (ignoring REV, folding and property order). It guards against mistakes and
stale previews. Access to the bench is the administrative permission boundary.
There is no web endpoint or permanent exception to the account setting.

## Controlled verification for DavSync Address Test

Only after separately approved installation and permission to test, choose a
quiet window. DavMail's final Graph version check is not atomic with PATCH.
Verify **Require DavMail Graph update protection** is selected and the existing
gateway advertises the capability. Stop if either is missing. Do not change
settings, edit another contact or repeat the completed update on Test Two.

1. In the local bench confirm exactly one linked **DavSync Address Test** on
   **Microsoft 365**. Use its Contact document ID from the form. Record the
   selected Address, current and historical Address IDs, disabled flags,
   Dynamic Link row IDs and resolved move/removal history. Note Contact and
   Address counts and the unique linked UID and href locally. Keep identifiers
   private. The existing Frappe Business street must already be **55 Business
   Road**. No address edit is made by this command.
2. Run the existing read-only inspection and preview in the same Bash session.

```bash
cd ~/frappe-bench
read -r -p 'Exact Contact document ID for DavSync Address Test: ' contact
account='Microsoft 365'
inspect_one() {
  (cd sites && ../env/bin/python ../apps/davsync/scripts/inspect_carddav_update.py \
    cityarch.local "$account" "$contact" --home '30 Test Road' --work '55 Business Road')
}
one=(bench --site cityarch.local davsync-push-one --account "$account" --contact "$contact"
     --expect-street work '50 Business Road' '55 Business Road')
inspect_one && "${one[@]}"
```

3. Require push off, no pending review or unresolved write, verified UID,
   unchanged listed href and ETag, accepted card matching the remote, and
   advertised protection. Require Home / Business / remaining counts of
   1 / 1 / 0 on both sides. Home must match **30 Test Road** on both sides.
   Local Business must match **55 Business Road** and remote Business must
   still be **50 Business Road**. The preview must report only `addresses`.
   The optional `--expect-street ROLE OLD NEW` check requires one private,
   current address eligible for correction and verifies the complete vCard
   differs only by that street, apart from REV, folding and ordering. The
   supported roles are `home`, `work` and `other`. Keep this check for this test.
4. Only with explicit approval of that preview, run once in the same shell.

```bash
read -r -p 'Approved preview code: ' approval
"${one[@]}" --approve "$approval"
```

5. Require the command to confirm read-back and committed metadata. It compares
   account, UID, href, changed ETag, accepted parsed remote card and sync
   timestamp using a fresh database connection after the normal commit.
   Run `inspect_one` again. The listing, GET, accepted and proposed cards must
   agree, both street checks must pass locally and remotely and the remaining
   count must be zero. Compare the saved local relationships, history, selection
   and counts. Confirm one original Outlook contact with both addresses and
   no duplicates. No write should be pending. Leave account push off.

On failure or ambiguous output **stop without repeating the command**. Use
`inspect_one` for remote reads only and check both intent lists. A failed
response or a verification error after commit can follow a successful remote
change. Follow [update recovery](carddav-update-recovery.md) for a held write.
Never clear a hold manually or fall back to creation, account push or another PUT.
