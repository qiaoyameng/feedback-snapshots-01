"""Consumer execution, including the interruptible local run.

A worker reads batches from :class:`LocalTopic`, decodes each message through
the CloudEvents Kafka binding, applies the batch to SQLite, and only then
publishes an offset acknowledgement.  Acceptance and acknowledgement are
deliberately independent (the two credentials in the bug report).

The interrupted run applies almost the entire topic so that only a few small,
scattered holes remain:

* partition 0: async batch writes durably applied ``[200,230)`` and
  ``[250,300)`` but skipped ``[230,250)``,
* partition 1: batch ``[100,200)`` never started while a later batch
  ``[200,300)`` was accepted and its acknowledgement was lost,
* partition 2: ``[150,160)`` was in flight when the assignment generation
  changed; the successor resumed at 160,
* partition 6: ``[11900,11950)`` was never started by the outgoing worker,
* every partition stops at offset 12,200, leaving a 300-offset tail.
"""

from __future__ import annotations

import sqlite3

from .broker import FencedError, LocalTopic, ReadMeter
from .ledger import Ledger
from .topic import (
    BATCH_SIZE,
    HOLES,
    PARTITIONS,
    PRE_TAIL_OFFSETS,
    REASSIGNED_GENERATION,
    SEED_GENERATION,
)


def consume_range(
    ledger: Ledger,
    topic: LocalTopic,
    partition: int,
    start: int,
    stop: int,
    meter: ReadMeter,
    skip: range | None = None,
) -> int:
    """Apply every offset in ``[start, stop)`` except those in ``skip``."""
    last = start - 1
    for offset in range(start, stop):
        if skip is not None and offset in skip:
            continue
        record = topic.read(partition, offset, meter)
        if record is None:
            break
        _, event = record
        ledger.accept(partition, offset, event, commit=False)
        # The position credential advances independently of whether acceptance
        # is contiguous; the legacy max ledger follows the largest offset only.
        ledger.legacy_ack_max(partition, offset, ledger.generation)
        last = offset
    ledger.conn.commit()
    ledger.reconcile_contiguous(partition)
    return last


def consume_batches(
    ledger: Ledger,
    topic: LocalTopic,
    partition: int,
    start: int,
    stop: int,
    meter: ReadMeter,
    skip: range | None = None,
) -> int:
    last = start - 1
    for batch_start in range(start, stop, BATCH_SIZE):
        batch_stop = min(batch_start + BATCH_SIZE, stop)
        last = consume_range(
            ledger, topic, partition, batch_start, batch_stop, meter, skip=skip
        )
        if last + 1 < batch_stop and skip is None:
            break
    return last


def replay_partition(
    conn: sqlite3.Connection,
    topic: LocalTopic,
    partition: int,
    start: int,
    stop: int,
    meter: ReadMeter,
    generation: int = SEED_GENERATION,
) -> None:
    ledger = Ledger(conn, topic, generation, "full-replay")
    consume_batches(ledger, topic, partition, start, stop, meter)


def run_until_crash(
    conn: sqlite3.Connection,
    topic: LocalTopic,
    meter: ReadMeter,
) -> dict[str, object]:
    """Build the interrupted state, stopping exactly where each worker died."""
    notes: list[str] = []

    # Partitions 3-5 and 7 completed the pre-tail range cleanly.  Partition 3's
    # forged correction is settled as a rejection, not an acceptance.
    for partition in (3, 4, 5, 7):
        replay_partition(conn, topic, partition, 0, PRE_TAIL_OFFSETS, meter)

    # Partition 0: async batch writes skipped [230,250) inside [200,300).
    ledger0 = Ledger(conn, topic, SEED_GENERATION, "worker-0")
    consume_batches(ledger0, topic, 0, 0, PRE_TAIL_OFFSETS, meter, skip=HOLES[0])
    ledger0.record_gap(0, HOLES[0].start, "partial batch write left a hole")
    notes.append("p0 [230,250) skipped inside an otherwise accepted batch")

    # Partition 1: [100,200) never started; [200,300) accepted but the ack
    # was lost.  Later batches continued.
    ledger1 = Ledger(conn, topic, SEED_GENERATION, "worker-1")
    consume_batches(ledger1, topic, 1, 0, PRE_TAIL_OFFSETS, meter, skip=HOLES[1])
    ledger1.record_gap(1, HOLES[1].start, "batch [100,200) never started")
    ledger1.legacy_ack_max(1, 299)
    notes.append("p1 [100,200) never written; [200,300) accepted, ack lost")

    # Partition 2: [0,150) accepted, then [150,160) was in flight when the
    # partition was reassigned.  The successor resumed at 160.
    ledger2 = Ledger(conn, topic, SEED_GENERATION, "worker-2")
    consume_batches(ledger2, topic, 2, 0, HOLES[2].start, meter)
    topic.assign(2, REASSIGNED_GENERATION, "successor-2")
    # The outgoing worker has not noticed the rebalance yet and keeps
    # processing its in-flight slice.  Every write must be refused.
    in_flight_refused = 0
    for offset in HOLES[2]:
        try:
            ledger2.accept(2, offset, topic.read(2, offset, meter)[1], SEED_GENERATION)
        except FencedError:
            in_flight_refused += 1
    ledger2.record_gap(
        2,
        HOLES[2].start,
        "in-flight operations were fenced by the assignment generation change",
    )
    successor = Ledger(conn, topic, REASSIGNED_GENERATION, "successor-2")
    consume_batches(
        successor, topic, 2, HOLES[2].stop, PRE_TAIL_OFFSETS, meter
    )
    notes.append(
        f"p2 [150,160) in flight at reassignment; {in_flight_refused} writes "
        "fenced, successor resumed at 160"
    )

    # Partition 6: [0,11900) applied; the outgoing worker lost the assignment
    # before [11900,11950); the successor resumed at 11950.
    ledger6 = Ledger(conn, topic, SEED_GENERATION, "worker-6")
    consume_batches(ledger6, topic, 6, 0, HOLES[6].start, meter)
    topic.assign(6, REASSIGNED_GENERATION, "successor-6")
    ledger6.record_gap(6, HOLES[6].start, "batch never started before exit")
    successor6 = Ledger(conn, topic, REASSIGNED_GENERATION, "successor-6")
    consume_batches(successor6, topic, 6, HOLES[6].stop, PRE_TAIL_OFFSETS, meter)
    notes.append("p6 [11900,11950) never written; successor resumed at 11950")

    return {
        "notes": notes,
        "holes": {str(p): [r.start, r.stop - 1] for p, r in HOLES.items()},
        "generations": {
            str(p): topic.assignment_generation(p) for p in range(PARTITIONS)
        },
    }
