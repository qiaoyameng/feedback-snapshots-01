# Acceptance: per-field schema approval across v0.3 and v1.0

This directory contains a terminal-rerunnable acceptance suite for a mixed
CloudEvents batch where v0.3 `schemaurl` and v1.0 `dataschema` declare the same
schema address. The address is not enough: each field may have been approved
under a different definition revision, a different source scope, or a later
signed erratum.

Everything is local and deterministic:

- Actual SDK messages: fixtures are produced by `to_structured_event` with
  `cloudevents.core.v03.event.CloudEvent` and
  `cloudevents.core.v1.event.CloudEvent`, then parsed back through
  `from_http_event`.
- Real definitions: two JSON Schema 2020-12 revisions sharing
  `https://schemas.relay.example.org/site-record`, with different `radios` and
  `status` nodes.
- Verifiable signed times: every local key is an HMAC key file in
  `data/keys`; releases, approvals, fixtures, journals, and artifacts carry
  `signature.signedAt`, and the verifier recomputes the HMAC over canonical
  JSON, including the signature metadata.
- Independent expectations: `expectations.py` transcribes the signed window
  and digest evidence; it is not derived from engine output.

## Run

From the repository root:

```sh
.venv/bin/python -m acceptance.cli > acceptance-report.json
.venv/bin/python -m pytest -q -o addopts= tests/test_acceptance
```

The CLI exits non-zero if any fixture expectation, fault detection, or signed
artifact/checksum check fails. Use `--json` for the same full report; the
default output is already JSON for stable diffing.

## What the fixtures cover

`fixtures/*.json` are signed envelopes containing a real SDK message. The
paired cases make the regression unambiguous:

| Case | v0.3 raw evidence | v1 raw evidence | Resolution |
|---|---|---|---|
| `paired-source-b-v03` / `paired-source-b-v10` | `radios` is integer; `note` null | `radios` is number; `note` null | erratum applies to both |
| `paired-source-a-v03` / `paired-source-a-v10` | `note` absent | `note` null | absence is not null |

Other cases cover:

- `absent-vs-null-source-a`: both fields missing, so `rawType == "missing"`.
- `no-null-vs-null-source-a`: explicit nulls validate as null, not missing.
- `overlap-site-source-acc`: `site` has two overlapping approved windows and
  is reported as a conflict with both approval and schema-node digests.
- `overlap-status-single-source-acc`: `status` conflict window is separate;
  after the `site` conflict window the status resolves to revision 3.
- `overlap-site-source-b-only-r3`: only one site approval covers the source
  and instant.
- `late-erratum-source-b`: the 2026-09-20 signed erratum retroactively applies
  to source B's `radios` and `status`, while `site` remains revision 3.
- `late-erratum-invalid-source-b`: post-erratum `status` outside the new
  `oneOf` is reported as `invalid`.
- `late-erratum-not-source-a`: the same instant from source A is not covered
  by the erratum; revision 1 governs and `radios` is invalid.

Each field output contains the raw type, value, selected release and approval,
schema pointer, release digest, node digest, validity, governing windows,
signed times, retroactivity, and rejected approvals with reasons.

## Regression evidence

The report compares three deliberately faulty readers against the same
fixtures:

- `address-only`: checks only that `schemaurl`/`dataschema` equals the shared
  address. It misses per-field revision/scope/erratum evidence.
- `whole-event-single-revision`: applies one revision to every field.
- `stale-artifact`: reads `artifacts/legacy-reader.v0.json` and rewrites newly
  approved fields to an old release. Its `direction.overseenBy` and
  `registryPointers` are checked as the stale artifact contract.

Every mode must detect every fixture (`missed == []`).

## 50k incremental read-volume

`data/batch-index.json` is a signed source-sharded index for 50,000 records
with multiple fields each. `data/journals/` holds five signed shards:

- `source-a`: 5,000 records, including one pending record with two fields
  (`radios`, `status`);
- `source-b`: 15,000 records;
- `source-c`/`source-d`/`source-e`: 10,000 each.

The incremental audit opens the signed index and only the `source-a` shard,
verifying every record signature in that shard and finding the pending item. It
does not open the other four shard files. The measured result is approximately
`4,552,282 / 45,496,865 = 0.10006`, below one-fifth of the full batch. The
report includes the exact file-by-file byte meter, not a wall-clock estimate.

## Rebuilding material

The checked-in material is reproducible:

```sh
.venv/bin/python -m acceptance.build_fixtures --all
```

That regenerates local keys, five signed definition releases, thirteen
field/source approvals (including two overlapping windows and the late
erratum), fixtures, the 50,000-record journal, and signed checksums. It does
not regenerate `artifacts/legacy-reader.v0.json`, which is intentionally a
stale signed artifact.

## Files

- `acceptance/canonical.py`: canonical JSON, HMAC signing, timestamp parsing.
- `acceptance/schema.py`: revision-local JSON Schema validation.
- `acceptance/material.py`: signed loading, byte meter, pointer digests.
- `acceptance/engine.py`: per-field resolution and SDK message evaluation.
- `acceptance/scale.py`: sharded index, incremental audit, full-batch proof.
- `acceptance/faults.py`: the three regression readers.
- `acceptance/cli.py`: machine-readable report and exit status.
- `tests/test_acceptance/test_schema_acceptance.py`: acceptance tests.
