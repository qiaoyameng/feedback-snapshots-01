# daypart — reference-time reconstruction and UTC day partitioning

Rebuilds per-sample reference timestamps from device calibration orders and
partitions samples into UTC days, on top of append-only MessagePack row
stores.  Supports incremental recalibration: a single local calibration order
re-resolves only the affected boot segments, re-reads only the affected rows,
and atomically republishes only the affected day partitions.

## Data model

- **Sample row** `[device, boot, counter, value]` — a device reports the same
  local `counter` values again after a reboot, so the true boot segment is
  `(device, boot)` and each segment is calibrated independently.
- **Calibration order** `[device, boot, counter, utc_ms, revision]` — anchors
  one local counter of one boot segment to a UTC instant.  All orders of the
  same revision must imply the same base (`utc_ms - counter * tick_ms`);
  a revision whose orders disagree is *disputed* and not provable.
- **Reference time** — `utc_ms(sample) = base + counter * tick_ms`, taken from
  the true boot segment, the sample counter, and the **highest provable
  revision**.  A disputed revision can never override samples whose time is
  already determined by a provable revision of the same segment.
- **Day partition** — `day = utc_ms // 86_400_000`.  Rows that genuinely cross
  UTC midnight land in the new day; the old whole-day-by-last-anchor behavior
  (`legacy_whole_day_assign`) is kept only to document and test the fix.

## Ingestion and publication

- Ingestion is idempotent: resubmitted orders or source rows are exact
  duplicates of already-seen content and produce no new result, even when
  supplemental orders and source data are resubmitted interleaved.
- Every publish is one entry in `pipeline.publications`; a recompute that
  changes nothing publishes nothing.
- Each day partition is a MessagePack file replaced atomically (temp file +
  `os.replace`), signed (HMAC-SHA256) and recorded in `manifest.json`.
  Affected days each become one complete new version — readers never see a
  half-written mix.  Signed historical versions are retained under
  `history/` and can be reopened with signature verification
  (`Publisher.reopen`).

## Acceptance map

| Requirement | Where |
| --- | --- |
| Row positions MessagePack actually reads | `RowStore.read_log` (`daypart/store.py`), `daypart/tests/test_read_positions.py` |
| Two publications (full + incremental) | `Pipeline.publications`, `daypart/tests/test_midnight.py` |
| Affected partitions only | `Pipeline.submit_anchors`, `daypart/tests/test_publish.py` |
| Incremental < 30% of full recompute, added peak <= 64 MiB | `daypart/benchmark.py` (1M samples) |
| No half-version mixing across affected days | atomic per-day replace, `test_failed_publish_leaves_complete_old_version` |

## Run

```sh
.venv/bin/python -m pytest daypart/tests -q
.venv/bin/python -m daypart.benchmark
```
