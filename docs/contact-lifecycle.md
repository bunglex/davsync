# Contact lifecycle and first export

Development behaviour on the 0.5.0 contact-authority branch. No existing accounts or data need conversion. Confirm capabilities from the running code because the version number alone is insufficient.

## Local decisions

Archive retires a Contact. Exclude pauses its sync. Clear each flag separately to resume eligible work. Both preserve identity and accepted data. A change of owner or visibility suspends an ineligible push. A linked or unsettled Contact cannot be trashed. Use normal Frappe permissions and document saves. Keep reviews and intents until reconciled. A missing or stale ETag cannot authorise replacement. A reviewed remote absence invalidates the old ETag. Restoration cannot create a replacement card automatically.

There is no remote contact deletion operation. Obsolete delete jobs stop without transport. The contact transport also rejects DELETE. Calendar event management retains its independent controls. Treat uncertain deletions from older workers as incidents. Stop writes, inspect a fresh listing and the exact UID, href, ETag and accepted card, then review the provider's recovery options. Never replay the deletion.

The independent limit reserves at most 20 attempts per account per hour. Attempt 21 switches push off using a separate MariaDB transaction. The Redis counter expires independently. A rollback, stale worker settings or counter expiry cannot re-enable push. This is defence in depth for a future authorised path. Ordinary local operations consume zero reservations. Only an authorised account administrator should consider re-enabling push after stopping workers, checking logs and queued jobs, resolving intents, inspecting the book and confirming the cause. Do not reset the counter to resume work.

## Creating one card

A Contact save, Address save, scheduled scan or manual batch can only update an existing link. Pulls can still import or review provider records. The existing [single update](single-contact-update.md) with push disabled remains separate.

For a first export an administrator must run the bench command on one explicit site with one exact account and one exact Contact. Use the site's normal bench wrapper. The following describes an operator procedure for a separately authorised environment. A preview reads the address book.

1. Check the intended destination, complete the initial pull and resolve pending writes and possible duplicates. Confirm that push is enabled and the active Contact is visible to that account.
2. Preview with `davsync-push-one --first-export --account <account> --contact <contact>`. Review the Contact, address roles and destination. The approval digest covers the current proposal, local versions, account and listing.
3. For an authorised export only, repeat those arguments with `--approve <digest>`. The command rechecks everything under the account lock. It reserves an intent before a conditional create, checks the server-assigned identity and reads committed state separately. Incomplete listings, identity remnants and ambiguous matches stop the operation.
4. For an uncertain result inspect the intent and remote identity read-only. A matching name alone cannot resolve an identity. Never retry an unresolved create or update. See [update recovery](carddav-update-recovery.md).

Full listing review costs provider reads. A remote edit can still race a listing. Require provider-specific acceptance testing before enabling a book.

## Addresses and installation

Only current direct Personal, Office and Other associations supply personal ADR entries. WORK and BUSINESS use the same slot. PREF alone and an untyped ADR use Other. Preserve unfamiliar labels and hold ambiguous edits. Billing and Shipping remain separate. If an accepted ADR would be lost through a commercial classification, compare the accepted vCard, active links and provider version before allowing a change. Do not silently retag a shared Address.

A local move records an exact former association in the existing change history without provider data. Callers must check local eligibility and versions, attach the replacement, record the move and save the preference in one transaction. Ordinary Address edits compare affected owners before and after commit. Rollback discards callbacks. A worker rechecks eligibility and the accepted version before writing.

Stop schedulers and workers before upgrading. Snapshot database, files, pending preferences, reviews, intents and queues. Inspect pre-existing jobs. Load the connector on every worker before enabling dependent features. Check the imported path and run simulated transactions on a separate restored copy. Restore matching application versions, data and settings together if rollback is needed. Keep older workers stopped until old jobs, new history and any remote outcomes are reconciled. A database restore cannot undo a remote write.

## Local safeguards for 2E.2.19.6.1

A full book must describe each card once with a usable validator. A collection response alone can describe an empty book. An unsupported optional property need not invalidate other properties. Only an explicit resource 404 in an incremental report denotes a deletion. Missing, denied, malformed, duplicate and inconsistent downloads stop absence decisions and checkpoint advancement. Obtain a complete listing before retrying a read.

First-export approval also covers the canonical inventory, UIDs, validators and card content. After the single conditional PUT, both the returned and reconciled paths must be new. The UID must be fresh, any returned validator must match, and the exported fields must agree after parsing. Provider-assigned identifiers, folding, revision metadata and equivalent phone formatting can change. A mismatch or a failure to commit locally leaves the durable reservation in place. Stop and investigate read-only. Never clear the intent to resend the request.

A local Address change for a visible linked push recipient marks the Contact pending in the same transaction using the existing empty sync timestamp. This preserves Contact.modified, the accepted vCard and remote identity. A lost job or failed pre-write read can then be picked up by a later scheduled scan after backoff. The account lock, pending intent checks and batch limit still apply. The marker applies to new changes. There is no bulk marking of previously saved records.

Incoming personal address review excludes Billing and Shipping, including untyped Shipping. Adding the first personal address fills a blank preference only when there were no active direct addresses. A selected indirect Billing address remains selected. An explicit move or removal still follows the selected personal relationship.

## Local safeguards for 2E.2.19.6.2

Match stored links, pending reviews and DAV responses by validated path within the account collection. Keep the original URL for requests. In a reviewed book a confirmed absence queues one review before the checkpoint moves. **Archive** and **Keep locally** both require a fresh complete book. A missing, repeated or relocated UID, conflicting path, incomplete download or changed validator holds the decision. Reconcile any outstanding write first. An incomplete pull also holds the scheduled outbound scan.

After an approved conditional create, compare the returned URL's GET and the canonical multiget separately with the approved fields. Both must agree on one fresh identity and version. An alias, a provider-assigned UID and equivalent phone formatting are supported. A disagreement, timeout or failed local commit leaves an unresolved intent. Do not repeat the PUT. Scheduled retries for linked updates filter for owner or shared access before the batch limit and check visibility again under lock.

The optional CalDAV reader validates the collection, listing and downloaded events before inferring absence. A denied member or missing ETag cannot stand in for a deletion. A complete empty calendar can confirm absence. Switching calendars preserves previous Events and isolates reused relative filenames. Recurrence refreshes use current mappings only. These checks are separate from Microsoft Graph.

## Local safeguards for 2E.2.19.6.3

If a later incremental poll reports a pending deletion's UID at another URL, take one additional read-only inventory for the batch. Require complete downloads, unique identities, absence of the old path and agreement with the incremental validators and downloaded bodies. Check the locked Contact, pending deletion details and snapshot again. Follow the confirmed URL and refresh the same review. Keep the accepted card until review. Advance only to the incremental checkpoint. On ambiguity hold the checkpoint and the scheduled outbound scan. A live UID prevents both **Archive** and **Keep locally**.

First export still requires manual approval. When the provider assigns a different URL or UID, no other member can claim either original identifier. Verify the returned GET and listed card independently. An ambiguous response or failed commit leaves the Contact unlinked and the durable intent unresolved. Reconcile the original attempt before further writes. Never retry the creation PUT automatically.

Group cards contribute paths, UIDs, versions and validators to the evidence. They cannot own a Contact identity or participate in personal matching or adoption. A valid unrelated group allows export and deletion decisions. Incomplete and conflicting evidence blocks them. Remote Contact deletion remains disabled.

For optional CalDAV, scope Event ownership to the current Calendar Object mappings. While switching, keep old Events and require a complete listing before changing the inventory. Qualify a reused relative filename when possible. The account-wide Event key cannot represent competing collections with the same UID. Hold that case for review. A confirmed move within one collection carries the series, including cancelled occurrences. Recurrence refresh and ignore removal operate only on mapped members. Microsoft Graph uses its own integration.

## Local safeguards for 2E.2.19.6.4

A depth-one CardDAV PROPFIND must identify the requested address book exactly once, even when all returned members are valid. The collection may omit its sync token. An empty book still requires that collection response. Incremental sync reports and the separate CalDAV calendar query can return just members.

If the collection response is absent, duplicated or invalid, repeat the read with complete evidence before deciding a deletion, following a delayed move or approving a first export. A valid unrelated group can stay in the book. If verification fails **after** an approved PUT, keep the unresolved creation intent and the unlinked Contact. Check the returned and requested identities against a complete book and reconcile the original attempt. Restoring a complete listing does not authorise a second PUT. Remote Contact deletion remains disabled.

When a CalDAV series moves within one calendar, an unsupported destination or local save failure holds the checkpoint. The original mapping, appointments and cancelled exceptions remain in place. Correct the destination so that it can be read within the existing recurrence limits, then retry the listing. A successful retry transfers the existing Events to the new URL. An unsupported update at an unchanged URL keeps its normal skip behaviour. These rules do not apply to Microsoft Graph.

## 2E.2.19.6.5 · Check the collection type

For a full CardDAV listing, including fallback from an expired token, require one successful response for the requested URL. Its resource type may contain the DAV collection marker, the CardDAV addressbook marker or both, once each. Namespace prefixes can vary. A CalDAV calendar, another resource type or a malformed marker invalidates the evidence even alongside an addressbook marker. Providers supplying additional type markers need compatibility review before relying on their listings. A sync token is optional. A valid empty book and an unrelated valid group remain supported.

On failure, keep the last checkpoint, pending reviews, retry state and mappings. Obtain a fresh, valid listing before Archive, Keep locally, a delayed move or first export. Review the current Contact and destination again before approving creation. After one approved PUT, an invalid verification listing leaves the Contact unlinked and the write unresolved. Reconcile that attempt read-only, even after a restart. A later valid listing does not authorise replay.

This check applies to the full address book. Incremental REPORT and CalDAV member queries keep their own rules. First export still needs manual approval. Remote Contact deletion stays disabled and the existing postal and pull-only restrictions still apply.

## 2E.2.19.6.7 · Verify complete DAV responses

The CalDAV full pull checks the depth-zero response before issuing a calendar query. A missing resource type still permits a sync token as evidence. When present, the type must consist of DAV collection, CalDAV calendar or both, each once. A CardDAV address book or another conflicting marker stops the pull even with a token. Check the configured calendar and obtain a valid response before retrying. Keep the existing Events, Calendar Objects and checkpoint during review. A complete, empty query on a verified calendar can still confirm absence.

DAV multistatus reads require HTTP 207, including incremental sync and multiget. A direct vCard GET requires HTTP 200. Partial content, a Content-Range header or a multipart byte range invalidates these reads even when the body parses. Keep the checkpoint and review state until a complete response is available. Recheck Archive, Keep locally, delayed moves and first export against that response. If verification failed after an approved PUT, reconcile the original write read-only and retain the unresolved intent.

No schema change or bulk sync is required. Reload all connector processes together before enabling any DAV work. Older code can infer absence from invalid evidence, so suspend affected jobs during a rollback and review pending writes before resuming.
