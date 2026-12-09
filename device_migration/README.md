# Device inventory migration rehearsal

This directory is a runnable governance rehearsal for merging two legacy
MongoDB device inventories.  It does not modify the driver.  It uses this
checkout's frozen `bson`/`pymongo` (PyMongo `4.20.2.dev0`, compiled
`bson._cbson` present) and real BSON documents under `artifacts/originals/`.

## Run

```sh
# From the repository root, using the frozen local environment.
.venv/bin/python -m device_migration.report
.venv/bin/python -m pytest -q device_migration/tests
```

`report` exits `0` only when every invariant passes.  It writes:

- `artifacts/report.json` - machine-readable evidence
- `artifacts/report.md` - the review copy
- `artifacts/manifest.json` - build pins and per-row origin identity
- `artifacts/originals/*.bson` - actual BSON rows used as the source of truth

No MongoDB server is required.  The query filters are the same `$binary`
equality shapes used against a live collection; `queries.filter_matches`
round-trips them through `bson.json_util` to show subtype is part of equality.

## The samples

| Batch | What it demonstrates |
| --- | --- |
| `ambiguous_no_java_record` | Old inventory has no Java/C# note.  Two legal current indexes remain; they differ on R1/R2 ownership. |
| `plain_binary_same_bytes` | A subtype-0 `Binary` whose bytes equal a subtype-4 UUID identity is not a UUID.  It stays readable as stored. |
| `same_bytes_legacy_and_plain` | Subtype 3 and subtype 0 rows with identical bytes: only the subtype-3 row can become a UUID. |
| `standard_uuid` | A subtype-4 row is unambiguous; legacy byte order must not change it. |
| `supervisor_evidence` | Supervisor supplies `CSHARP_LEGACY` plus a verified `R1 -> D2` card; the index collapses to `{R1: D2, R2: D3}`. |
| `conflicting_evidence` | Two cards claim `D2` for different historical devices.  This is rejected; the original query stays authoritative. |

## Rules enforced

1. **Source driver representation.**  A subtype-3 payload has no single UUID
   meaning.  The legacy byte order is a property of the whole old inventory
   (Java or C#), not something to guess per row.  A subtype-4 payload is always
   RFC 4122 order.
2. **BSON type and subtype.**  Subtype 0 is ordinary binary.  It never gains a
   UUID interpretation, even when the 16 bytes match one exactly.  Native
   decode with default options confirms the type: `Binary` for subtype 3/4,
   `bytes` for subtype 0.
3. **Whole-batch one-to-one registration.**  Every historical reference must
   resolve, and two references may not share one current device.  A locally
   plausible match that breaks another reference is rejected.

Every legal interpretation is additionally checked on three axes recorded in
`report.json` under `three_condition_check`: the stored element's source type
(subtype 3/4 vs plain subtype 0), a representation allowed for that element, and
the whole-batch one-to-one rule.  Evidence only verifies support; it cannot
invent a match for a plain Binary or for a ref with no type-compatible device.

## How evidence changes the answer

Before evidence, four ref/device combinations are type-compatible, but only two
survive the batch rule:

| Branch | R1 | R2 |
| --- | --- | --- |
| `JAVA_LEGACY` for the whole inventory | D1 | D2 |
| `CSHARP_LEGACY` for the whole inventory | D2 | D3 |

`batch.indices()` returns these in index order (`{R1: D1, R2: D2}` first, then
`{R1: D2, R2: D3}`); the branch table names which source representation
produces which row.  Per-row mixing is not a legal hypothesis because the
writer's representation is global:

- C# for R1 + Java for R2 resolves both to D2, violating one-to-one.
- Java for R1 + C# for R2 is one-to-one (D1/D3) but is still excluded, because
  it assumes two different source writers for one inventory.

Because the representation applies to the entire old inventory, the supervisor's
`CSHARP_LEGACY` note leaves one index.  The verified `R1 -> D2` card then
confirms it, and R2 is forced to D3.  Both ambiguities are eliminated.

If the supplied correspondence instead forces R1 and R2 onto the same device,
the card is inconsistent with the other card and the one-to-one rule.  The
rehearsal preserves the original query result and lists the two conflicting
evidence cards rather than rewriting a device.

## Replay

Confirmation is deterministic: the same batch, representation, and evidence
produce the same index and SHA-256 digest.  The report runs it twice and
compares.  Previously confirmed ownership is not allowed to drift on replay.
