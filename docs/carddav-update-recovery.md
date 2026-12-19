# Verifying an existing CardDAV contact after a failed PUT

Keep account push off during investigation. Never clear the contact's DAV fields,
delete a reservation, change a suffix by hand or try a creation PUT to repair an update.
A provider can apply the change before returning an error.

## Existing contact update holds

Run the normal site migration before using this revision. MariaDB and an independent
connection are required to persist the hold before a request leaves DavSync. Creation
reservations stay in CardDAV Write Intent. Each existing-contact PUT now has a separate
CardDAV Update Intent, including the original and canonical href, UID, account,
precondition ETag and a digest of the complete proposed card. No copy of the photo or
vCard is written into the hold. A unique key prevents a second outstanding attempt
for the same Contact. The successful metadata transaction also removes the hold.
An exception, worker exit or rollback leaves it visible to a new connection.

**Stop when an update is outstanding.** Scheduled contact operations for that
account, including pulls, stop until reconciliation. Backoff expiry cannot release
a hold. Check the CardDAV Update Intent list as System Manager. Keep outbound push
off. Inspect the individual link with the script below. For an enabled account,
after confirming ownership and no outstanding review, an administrator can run
the following from the bench, substituting the actual site, account and internal
Contact name. This performs remote reads and can commit local metadata or a review.

```bash
bench --site example.local execute davsync.carddav.push.reconcile_update \
  --kwargs '{"account":"Test Account","contact":"Synthetic Contact"}'
```

- `updated` requires matching identity, an exact listed member, changed ETag,
  agreement between listing and GET, and the full proposed card matching both the
  saved digest and current export. Line folding, ordering and REV are ignored.
- `review` transfers a different verified revision to a pending Conflict on a
  reviewed account in the same transaction. Inspect it before deciding. Keeping
  local changes can schedule another write if push is enabled.
- A missing, unchanged or ambiguous target, changed local proposal, identity
  mismatch or unreviewable conflict retains the hold. Investigate independently.
  There is no force release or timeout. A PUT may still be in flight even when
  an immediate GET returns the old contents. Never delete the row to force retry.

## DavMail Graph compatibility

The original 7.1.0-4498 gateway and the [issue 611 correction](https://github.com/mguessan/davmail/issues/611)
can resize and upload a picture or delete it when PHOTO is absent. A missing
property can mean a failed photo read. Existing-contact PUTs to detected DavMail
therefore stop before reservation unless that member GET advertises
`X-DavSync-Update: preserve-photo-v1`. The matching header travels with the
original If-Match. DavSync also rejects proposed photo changes and unexpected
full-card read-back differences. Deliberate outbound photo editing is unsupported.

For DavMail Graph, explicitly select **Require DavMail Graph update protection**
before testing, so loss of the Server header also fails closed. Use a direct,
trusted connection to one verified gateway. Do not use a proxy that strips headers,
replays requests or mixes gateway versions. Do not change gateway versions during
a write. Automatic detection uses the DavMail Server header or the capability.
Unrelated CardDAV servers do not need the extension.

The separate gateway development patch builds on 7.1.0-4498 plus #611.
For guarded updates it suppresses photo operations, checks item ID and changeKey
again, and sends one non-repeatable PATCH outside the throttling retry loop.
The [v1.0](https://learn.microsoft.com/en-us/graph/api/contact-update?view=graph-rest-1.0)
and [beta](https://learn.microsoft.com/en-us/graph/api/contact-update?view=graph-rest-beta)
contact update references do not document conditional PATCH semantics. DavMail
does not forward If-Match to Graph. Another client can still edit after the last
check and before the PATCH. A successful read-back cannot detect an intervening
edit that was overwritten. Keep account push disabled pending a separate decision.

## Development record, 19 December 2026

With #611, one conditional PUT for DavSync Address Test Two succeeded with HTTP
200, changing only the intended Business street from 20 to 25 Sample Road.
The original in-transaction compound assertion failed and the runner reported
rollback. Subsequent guarded verification reported current metadata without a
second write. The exact failed assertion and how convergence occurred remain
unexplained. Treat the incident as resolved. No metadata repair or repeat PUT.

For future separately approved acceptance, verify the matched gateway capability
read-only first. Use a disposable Outlook contact with a known synthetic photo.
Record a digest of its original full-resolution Graph photo bytes independently
of the vCard. Use one conditional address correction in a quiet window. Verify
byte-identical photo, notes, UID, href, changed listed ETag, full read-back,
address history, committed metadata and no outstanding intents or reviews.
Stop on uncertainty. Test stale edits separately on disposable data.

## What the 404 establishes

At 3088b6d the existing-contact branch reached `client.put_card` only after GET
of the linked resource, verification of its case-sensitive UID and an ETag check.
In reviewed mode a different ETag would have deferred the write or queued review.
The HTTP error interrupted the function before its normal GET and listing reconciliation.
The old local ETag therefore cannot establish whether the provider committed the edit.

The earlier compatibility changes preserve case-sensitive identifiers (5b830d53),
support tokenless listing (4d642c8b), reconcile a provider-assigned Location, UID
and ETag (2364b14f, b572a14e, 17def036), disable automatic PUT replay (6a80137f),
protect creation (1c7683b5, 125452d6, 9d620372), guard updates (580189aa) and
serialise account transactions (d2760c3d, 573c00ba, aeaa2ffc).

DavMail's [DAV handler](https://github.com/mguessan/davmail/blob/8879a87a52024a2251b6c5a7ee4a2efde9e7ab8d/src/java/davmail/caldav/CaldavConnection.java#L362-L371)
delegates PUT to the backend. The [Graph contact handler](https://github.com/mguessan/davmail/blob/8879a87a52024a2251b6c5a7ee4a2efde9e7ab8d/src/java/davmail/exchange/graph/GraphExchangeSession.java#L1800-L1915)
can complete the contact PATCH, process the [photo](https://github.com/mguessan/davmail/blob/8879a87a52024a2251b6c5a7ee4a2efde9e7ab8d/src/java/davmail/exchange/graph/GraphExchangeSession.java#L2087-L2118)
and reload the contact. A [later 404](https://github.com/mguessan/davmail/blob/8879a87a52024a2251b6c5a7ee4a2efde9e7ab8d/src/java/davmail/exchange/graph/JsonResponseHandler.java#L94-L106)
can propagate. The [EWS handler](https://github.com/mguessan/davmail/blob/8879a87a52024a2251b6c5a7ee4a2efde9e7ab8d/src/java/davmail/exchange/ews/EwsExchangeSession.java#L1508-L1617)
also performs work after the contact write. Other possibilities include a stale
alias, provider-side move or deletion between requests. Determine the installed
DavMail build, backend and failing operation from the local gateway log for the
original request time. Retain only method, operation, status and sequence.
Do not share mailbox paths, tokens, raw logs, identifiers or vCards.

## Safe read-only inspection

From the bench's sites directory, using the updated app, substitute the account
and synthetic Contact document names and the expected street values.

```bash
cd ~/frappe-bench/sites
"$HOME/frappe-bench/env/bin/python" ../apps/davsync/scripts/inspect_carddav_update.py \
  example.local 'Test Account' 'Synthetic Contact' \
  --home '30 Test Road' --work '55 Business Road'
```

The script starts a read-only transaction and allows only GET and PROPFIND.
It prints counts and comparison results. The expected street checks do not
replace full-card verification. It never pushes, pulls, queues or resolves a review.

| Result | Action |
| --- | --- |
| Push enabled, unresolved account intents, pending review or failed identity check | Stop and investigate. Leave the link and reservations intact. |
| Proposed card matches and ETag changed | The desired result is already present. Do not send another PUT. Allow normal reviewed inbound sync to converge with push off. |
| Both cards match | The accepted and proposed data already agree with the remote. Check the individual street results as well. |
| Only accepted card matches and ETag is unchanged | No visible correction on the server. Inspect DavMail logs and reproduce on the isolated provider before another controlled test. |
| Unexpected extra address, changed version with different contents, missing target or neither matches | Keep push off. Check for concurrent edits, provider transformations or a move and use reviewed inbound sync. |

For attempts predating durable update holds a later inbound sync may have advanced the accepted version. This snapshot
alone cannot establish which gateway call failed.

## Update and recovery rules

- A fresh GET and depth-one listing must agree on a member and version. If the linked
  href is absent from the listing, use only a unique listing candidate with the
  accepted ETag, a direct GET, the exact same UID and accepted contents. A recycled
  href, ambiguous candidate, inconsistent GET or link owned by another Contact stops
  the update. No fuzzy matching or guessed .EML/.vcf substitution is used.
- Only a single conditional PUT is issued per attempt. Preserve the exact provider
  validator in If-Match. A 412 remains a conflict. An HTTP 404 or lost transport
  response triggers read-only reconciliation. Success needs a changed, listed
  ETag, matching identity and the complete proposed card, including opaque fields.
  Folding, property order and REV can differ. An ordinary success also checks
  returned versions and parsed contact values. Unexpected provider normalisation
  can conservatively require inspection.
- Updates reuse the durable Contact UID, href, accepted raw data and ETag. After
  a local rollback a subsequent attempt can recognise the already-applied card
  without sending it again. An unverified result leaves the previous link intact.
  An outstanding update requires the reconciliation procedure above. A 404 never
  converts an update into a creation. Only creation uses CardDAV Write Intent.
  Pending or Uncertain creations continue to block account operations until reconciled.
- Each changed linked contact now incurs an additional address-book listing. Check
  gateway performance before enabling bulk writes. The listing contains ETags,
  not the contents of every contact. This is not a book-wide UID duplicate scan.

## Address boundaries

Only enabled Addresses with current Address.links rows for this Contact supply
postal values. Historical link IDs recorded by approved moves and removals stay
excluded even when the location is still enabled for another party. A selected
address, reverse link, shared Customer, Project or Site reference alone does not
grant export permission. Reviewed writes stop for an orphaned selection, ambiguous
roles or an untyped address outside Personal, Office and Other.

A direct active Contact link to a correspondence address is a publication decision.
Keep site-only associations in the owning app, separate from such links. A direct
Desk edit of a shared physical Address can affect every active correspondent.
Use the reviewed correction checks and record a move for a change of residence.
Before wider rollout, guard manual shared edits in the owning application and
define per-contact roles if one physical location has different uses across people.
Preserve former Dynamic Link rows and their review history. Deleting and recreating
a row gives it a new identity.

## Deployment and isolated verification

Back up the site and record the installed revision first. Check for pending app
changes before site migration. Fast-forward the app checkout to the tested commit,
run `bench --site <site> migrate`, clear the site cache and reload web and worker
processes in a maintenance window. No asset or calendar change is needed. Contact
UID and ETag capacity increases to 255 characters, href to 512. Migration retains
binary collation. It cannot reconstruct previously lost values. Keep matching
backups for rollback, especially after longer identifiers have been stored.

Use a disposable bench with synthetic accounts only and a dedicated loopback
Radicale test instance using the repository CI configuration. Never point the test
suite at a real mailbox or calendar.

```bash
cd ~/frappe-bench
DAVSYNC_TEST_SERVER=http://127.0.0.1:5232 bench --site davsync.test run-tests --app davsync
```

The HTTP tests inject a 404 either before the server write or after a real
Radicale write. Both require exactly one PUT and a single remote resource.
They exercise long encoded identifiers, Home and Business, retired Other, a
repeat attempt and disabled account push. These tests simulate the gateway's
observable responses. They do not access Microsoft services.

## Recovering a populated MariaDB site after the 2701aec fixture failure

In the 3088b6d schema the UID, href and ETag columns can be 140-character
binary-collated strings. The larger Custom Fields in 2701aec triggered an
unqualified `MODIFY carddav_uid varchar(255)` during fixture import. MariaDB
[retains the index and requires the complete column definition](https://mariadb.com/docs/server/reference/sql-statements/data-definition/alter/alter-table#modify-column).
Without an explicit collation the column inherits the table default. Two provider
IDs differing only in case can then conflict within one account. MariaDB 11.8.10
can report the duplicate as `account-NULL` even when both UIDs contain text.
Never deduplicate provider identifiers according to the table's default collation.

Frappe may commit the new Custom Field length before the physical ALTER fails.
The before_migrate hook checks the actual schema independently of those values.
It widens existing standard columns with explicit utf8mb4_bin, then aligns all
three Custom Field lengths before any fixture can trigger a full Contact schema
comparison. The hook checks both on every retry. Already correct columns and
metadata require no changes. The existing account/UID index stays in place.
An unexpected definition, including a wider custom column, requires inspection
before migration. No data rewrite or contact reimport is needed.

Keep the original backup and leave maintenance mode on. Upgrade the app checkout
to the fixed revision first. From the bench directory, run the following in one
Bash session, substituting the site, account and independently verified counts.
The checker only reads MariaDB and requires outbound contact sync to be off.

```bash
(
  set -e
  site=example.local
  proof=$(mktemp "$HOME/davsync-before.XXXXXXXX")
  echo "Keep the fingerprint file $proof"
  check_contacts() {
    (cd sites && ../env/bin/python ../apps/davsync/scripts/check_carddav_migration.py \
      "$site" 'Test Account' --total 938 --linked 937 "$@")
  }
  check_contacts > "$proof"
  bench --site "$site" migrate --skip-search-index
  bench --site "$site" clear-cache
  check_contacts --expect "$(cat "$proof")"
)
```

The first three counts should match the expected total, linked and distinct
binary UID counts. A lower fourth count confirms collisions under
utf8mb4_unicode_ci. The checker fingerprints the Contact names, DAV identifiers,
raw card hashes, sync timestamps, selected addresses and archive/exclusion flags.
It also checks full index coverage, final binary collations and Custom Field lengths.
Retain the original fingerprint for any interrupted retry. If validation fails,
keep maintenance mode on and investigate. Do not skip fixtures, disable unique
checks, drop the key or redeploy the unsafe revision. Only reload the application
and exit maintenance once the final check passes.
