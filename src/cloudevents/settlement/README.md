# Crash-resilient daily settlement (仓区日报日结)

A local daily-settlement pipeline built on the CloudEvents Python SDK. It reads
real CloudEvents from a durable inbox, keeps one consumption position per
source, deduplicates late revisions that cross snapshot/increment boundaries,
and seals versioned, HMAC-signed manifests that can be reopened and verified at
any later time.

## Components

- `inbox.py` — SQLite-backed `EventInbox`. Events are serialized and parsed with
  `cloudevents.core.formats.json.JSONFormat`, so stored and replayed objects are
  real `CloudEvent` instances. Per-source, per-business-day consumption
  receipts (`inbox_receipts`) track the high watermark and acked count. Writes
  and acknowledgements use durable transactions (`synchronous=FULL`, WAL) and an
  ack gate can withhold receipts to simulate delayed acknowledgements.
- `model.py` — `SourceRange`, `SourceGap`, `Receipt`, `EvidenceRecord` and the
  signed `Manifest`. Canonical JSON plus HMAC-SHA256 make every manifest
  independently verifiable; each version records the previous manifest digest.
- `engine.py` — `SettlementEngine`. Replay is a deterministic function of the
  inbox contents: events are grouped per `(source, seq)`, byte-identical
  redeliveries are skipped, and the highest-revision copy wins. Snapshot and
  increment copies of one revision therefore contribute exactly once.
- `events.py` — helper that builds warehouse CloudEvents (business day in
  `subject`; `seq`, `key`, `qty`, `op`, `rev` in the JSON payload).
- `cli.py` / `__main__.py` — the new settlement entry point.

## Entry point

```sh
python -m cloudevents.settlement ingest  --db inbox.db --events events.jsonl
python -m cloudevents.settlement settle  --db inbox.db --archive arc \
    --day 2026-12-08 --expected source-a=10000,source-b=10000
python -m cloudevents.settlement patch   --db inbox.db --archive arc \
    --day 2026-12-08 --source source-b --seq-from 10001 --seq-to 10050
python -m cloudevents.settlement reopen  --db inbox.db --archive arc --day 2026-12-08
python -m cloudevents.settlement receipts --db inbox.db --day 2026-12-08
```

## Guarantees

- **Interruptions are safe.** A failure hook (`after_replay`, `after_ack`,
  `before_manifest_write`, `before_patch_seal`) can crash a run. Reopening the
  inbox and rerunning yields the same valid counts, pending gaps and evidence as
  an uninterrupted replay; manifests are written atomically via a temp file and
  `os.replace`, so a crash never leaves a partial sealed version.
- **Under-delivery.** Missing sequences become explicit `SourceGap` ranges.
  Sealing is blocked unless `force_publish=True`, in which case the gaps are
  recorded inside the signed manifest.
- **Delayed receipts.** Unacked events block sealing with
  `ReceiptsPendingError`; once the gate releases them, the retry completes and
  matches a clean run.
- **Adjacent versions.** Every new manifest links the previous digest, and both
  the original and the next-day revised settlement reopen and verify.
- **Narrow patches.** `patch()` reads only the requested unacked slice of one
  source, carries the previously signed statistics (kept verbatim as
  `carried_statistics`) and preserves every other source's consumption range.
  At 200k events, a 50-message patch performs 50 reads — under one tenth of a
  full reopen.

## Tests

`tests/test_settlement/` covers the model, inbox, replay semantics and CLI, and
`test_recovery.py` runs the required 20 sources × 10,000 events (200,000 total)
through all three interruption scenarios, asserting byte-for-byte equivalence
with uninterrupted replays and the sub-one-tenth read budget for narrow patches.
