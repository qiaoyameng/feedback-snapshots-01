# Kafka consumer recovery diagnostic

A local, executable comparison of the two credentials a CloudEvents-over-Kafka
consumer keeps:

- the **position credential** records how far the partition has been consumed
  (the offset-commit analogue), and
- the **acceptance credential** records that the database durably applied the
  batch.

The sample shows why advancing a position from the largest acknowledged offset
loses interior records, then recovers from durable acceptances alone. All
message writes and reads go through this repository's Kafka binding
(`to_binary_event` / `from_kafka_event`), and the topic, assignment generations
and consumer state live in local SQLite files.

## Run

From this directory, with the repository's virtualenv:

```sh
PYTHONPATH=../../src .venv/bin/python -m recovery_demo
```

`recovery_demo` recreates the topic, builds the interrupted state, diagnoses it,
recovers, and compares the result with an uninterrupted full replay.

To exercise an **actual process exit and restart**, run the phases in two
interpreter processes:

```sh
PYTHONPATH=../../src .venv/bin/python -m recovery_demo prepare
PYTHONPATH=../../src .venv/bin/python -m recovery_demo recover
```

`recover` exits non-zero unless the recovered state is identical to the full
replay.

Run the assertions:

```sh
PYTHONPATH=../../src .venv/bin/python -m pytest -q -o addopts= tests
```

All artifacts are written to `_artifacts/` (or `--workdir`).

## Scenario

The topic has 8 partitions and 12,500 offsets each (100,000 messages). The
outgoing consumer applies all but 300 offsets per partition, leaving the
following state after it exits:

| Partition | Hole | Cause |
|-----------|------|--------|
| 0 | `[230, 250)` | async batch write skipped 20 records while committing the rest |
| 1 | `[100, 200)` | batch never started, while `[200, 300)` was accepted and its acknowledgement was lost |
| 2 | `[150, 160)` | in-flight when the assignment generation changed; all 10 writes fenced |
| 6 | `[11900, 11950)` | outgoing worker lost the assignment before the batch |
| all | `[12200, 12500)` | not consumed before exit |

Old v. new ledger per partition after the exit:

```text
partition  legacy max  correct confirmed
0          12199       229
1          12199       99     <- the lost-ack hole the max ledger hides
2          12199       149
3          12199       12199
4          12199       12199
5          12199       12199
6          12199       11899
7          12199       12199
```

A delayed acknowledgement from the previous successor (generation 2, offsets
12,599) arrives after the restarted process has generation 3. The position
ledger refuses it on both its own partition and the foreign partition in the
same payload. The legacy max ledger would have lifted both to 12,599.

Corrections:

- `p0/240` is authorized for the same business identity as `p0/140`; it
  becomes the new revision, and
- `p3/777` carries a token for another identity; it is rejected and the
  business row keeps its genuine earlier revision.

## Result

Measured on this machine with the repository's `.venv`:

- Recovery reads: **2,580** messages, versus **100,000** for the full replay
  (2.6%).
- Per partition: 300 tail offsets plus exactly the interior holes (`p0`: 320,
  `p1`: 400, `p2`: 310, `p6`: 350, others: 300).
- Confirmed through offset **12,499** in every partition, matching the
  uninterrupted replay row-for-row across acceptances, business state,
  rejections and positions.
- Partitions advance independently; no partition waits for a slow one.

## Layout

- `recovery_demo/topic.py` — deterministic events and the hole scenario
- `recovery_demo/broker.py` — local topic with SDK message encoding, assignment
  generations and a read meter
- `recovery_demo/ledger.py` — acceptance vs position credentials, generation
  fencing, and the legacy max-only ledger under diagnosis
- `recovery_demo/worker.py` — consumer runs, including the interrupted run
- `recovery_demo/recovery.py` — planner driven by durable acceptances
- `recovery_demo/scenario.py` — orchestration, delayed-ack experiment and
  comparison with an uninterrupted replay
- `recovery_demo/__main__.py` — CLI, including separate `prepare`/`recover`
  processes
