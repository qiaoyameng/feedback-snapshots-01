# CloudEvent archive regression

A terminal-runnable regression for a crash-safe, newline-framed archive of
structured CloudEvents.  It uses the real SDK `JSONFormat` for serialization
and feeds raw inbound bytes through the same fragmenting ingress a transport
would produce.

## Run it

From the repository root, using the project virtualenv:

```sh
# standalone terminal runner (all scenarios, including the 200k memory run)
.venv/bin/python tests/test_archive/run_archive_regression.py --root ./.archive-out

# keep it fast: skip the 20k -> 200k memory scenario
.venv/bin/python tests/test_archive/run_archive_regression.py --quick

# the same scenarios as pytest
.venv/bin/python -m pytest -q -o addopts= tests/test_archive
```

The standalone runner prints `PASS`/`FAIL` per scenario and a non-zero exit
code on any failure.  Drivers (`_crasher.py`, `_memload.py`) run in fresh
interpreters so a hard process kill and cross-process memory measurement are
real, not simulated in-process.

## What is covered

| Scenario | What it proves |
| --- | --- |
| `chunkings` | One identical byte stream reassembles correctly under one-byte, three-byte, seven-byte, multibyte-boundary and deterministic random cuts. |
| `utf8-crlf` | Cuts land inside multibyte UTF-8 sequences and between `CR` and `LF`; external raw-UTF-8 events and CRLF framing round-trip byte-for-byte in value. |
| `no-delimiter` | A JSON object that is syntactically closed but has no trailing `LF` is never acknowledged, never reaches a sealed volume, and is invisible after reopen. |
| `truncation-retry` | A cut inside a multibyte body acknowledges only complete frames; retransmission from the last acknowledged boundary restores full order. |
| `crash-reopen` | The process hard-exits after `fsync` but before the confirm-close rename; the half volume is quarantined, the official entry stays empty, and the retried batch yields only complete, verified records. |
| `independent-volumes` | Earlier sealed volumes parse on their own regardless of later volumes. |
| `record-cap` | Frames at exactly `MAX_RECORD_BYTES` are accepted; anything larger (text or binary `data_base64`) raises before writing and cannot grow past the cap; corrupt frames are rejected. |
| `memory-scale` | Same record bodies and chunk distribution at 20,000 and 200,000 lines: peak RSS grows by no more than 32 MiB, with legal large objects interleaved throughout. |

## Wire producers

* `sdk_wire` serializes through `JSONFormat.write`, which escapes all
  non-ASCII text to `\uXXXX` sequences (pure ASCII wire bytes).
* `external_wire` builds a valid structured event with `ensure_ascii=False`,
  leaving genuine multibyte UTF-8 on the wire, optionally framed with CRLF.
* `binary_wire` carries a bytes payload, emitted by the SDK as `data_base64`.

Both producers deserialize through `JSONFormat.read`, and every read-back
record is compared on data, timestamp and identity attributes
(`id`, `source`, `type`, `specversion`).

## Durability model

* Frames are only acknowledged once their terminating `LF` is written.
* Volumes are written as `segment-N.open` and atomically renamed to
  `segment-N.closed` after flush + `fsync` (and a directory fsync).  The read
  path only globs `.closed` and opens volumes read-only.
* A kill in the save-to-confirm window leaves an `.open` volume; the next
  writable open moves it to `.quarantine` and the batch is retried.
* The writer streams frames straight to disk and the reader iterates one line
  at a time, so resident memory does not depend on the number of archived
  lines.
