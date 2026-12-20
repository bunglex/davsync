# Check contact exports before enabling push

Keep account push disabled and avoid **Push All** during the check. An imported contact can be
up to date with the provider while the vCard generated from local fields differs. A later
edit to one field could then send unrelated changes.

## Run the candidate without deployment

Use a reviewed candidate commit already available in the local DavSync repository.
Run from the bench root, replacing the placeholder with its full Git SHA. The temporary
directory contains source code only. The installed checkout and running workers stay on
their current version. The candidate must support the installed schema.

```bash
(
  set -eu
  set -o pipefail
  candidate='<verified commit SHA>'
  test "$(git -C apps/davsync rev-parse --verify "${candidate}^{commit}")" = "$candidate"
  scratch=$(mktemp -d)
  trap 'rm -rf -- "$scratch"' EXIT
  git -C apps/davsync archive "$candidate" | tar -x -C "$scratch"
  cd sites
  PYTHONPATH="$scratch" ../env/bin/python -B "$scratch/scripts/audit_carddav_export.py" \
    example.local 'Address Book'
)
```

Substitute the site and exact account name as needed. The script checks the loaded
source path and requires an enabled Frappe-authoritative account with push disabled.
It compares all contacts linked to that account in a read-only database transaction
and rolls back. It uses saved cards and makes no DAV requests. It prints aggregate
counts only. Inconsistent links or an exception stop the assessment.

## Read the results

- `matching` and `differing` count rendered cards compared with the accepted cards using
  the outbound comparison, ignoring REV. Together they must equal `linked`.
- Other counts overlap and zero categories are omitted. `fewer_phones` and `fewer_emails`
  count contacts losing properties. `missing_distinct_*` compares values after import
  normalisation. Check both because losing a label alone can affect a provider slot.
- Address categories distinguish individual components from unmatched or ambiguous
  roles. History and disabled link flags describe the contact and do not establish
  the cause of a difference. Country equivalence uses the configured import rules.
- `unrecognised_country_hold` counts proposals that would change or remove an address
  containing an unresolved provider country. `uk_nation_hold` counts changes that could
  lose a UK nation or carry it to a different location. Both remain visible in
  `differing`. The update guard blocks the PUT before creating a write intent.
  Resolve the [postal country](contact-review.md#uk-postal-labels) at source and pull
  before retrying. These counts are comparisons, not outstanding write intents.
- `wire_only` means the parsed managed fields agree but the vCard still differs.
- Investigate unexplained differences before enabling writes. This check does not
  determine remote freshness, queued operations, write eligibility, or whether any
  unlinked contact duplicates an existing provider record.

## Preservation rules

An unchanged Frappe phone or email row can represent multiple provider entries.
DavSync retains their original labels and spelling on unrelated edits. An ambiguous
edit that would discard one of those entries stops before a conditional PUT or update
intent. Review the repeated entries in the provider first and pull the resolved
version. Deliberate removal of a unique entry is still an edit.

An unchanged name or organisation retains its provider representation. Editing one
address component preserves the other components when the correspondence role
matches uniquely. Historical links and disabled locations remain excluded.
