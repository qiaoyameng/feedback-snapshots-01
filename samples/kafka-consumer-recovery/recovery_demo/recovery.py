"""Recovery planner and executor.

Recovery is driven by the acceptance credential, not by the position ledger or
the legacy maximum offset.  For every partition it:

1. computes ``confirmed`` as the longest prefix of offsets with an acceptance
   or rejection receipt,
2. lists the *interior* missing offsets (holes strictly below the highest
   receipt) as pending records with supporting evidence,
3. reads only the holes plus the unconsumed tail.

Because interior holes are read individually and the tail is streamed once,
total reads stay a small fraction of a full replay.  Partitions do not wait for
one another: each advances independently, in parallel in a real deployment and
sequentially per partition here.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

from .broker import LocalTopic, ReadMeter
from .ledger import Ledger
from .topic import PARTITIONS


@dataclass
class Pending:
    offset: int
    reason: str
    evidence: str

    def as_dict(self) -> dict[str, object]:
        return {"offset": self.offset, "reason": self.reason, "evidence": self.evidence}


@dataclass
class PartitionPlan:
    partition: int
    confirmed_through: int
    highest_receipt: int
    pending: list[Pending] = field(default_factory=list)
    tail: tuple[int, int] | None = None

    @property
    def read_offsets(self) -> int:
        return len(self.pending) + (self.tail[1] - self.tail[0] if self.tail else 0)

    def as_dict(self) -> dict[str, object]:
        return {
            "partition": self.partition,
            "confirmed_through": self.confirmed_through,
            "highest_receipt": self.highest_receipt,
            "pending": [p.as_dict() for p in self.pending],
            "tail": list(self.tail) if self.tail else None,
            "read_offsets": self.read_offsets,
        }


def receipts(conn: sqlite3.Connection, partition: int) -> set[int]:
    rows = conn.execute(
        """
        SELECT offset FROM acceptances WHERE partition = ?
        UNION
        SELECT offset FROM rejections WHERE partition = ?
        """,
        (partition, partition),
    )
    return {row[0] for row in rows}


def build_plans(
    conn: sqlite3.Connection,
    topic: LocalTopic,
) -> list[PartitionPlan]:
    plans: list[PartitionPlan] = []
    for partition in range(PARTITIONS):
        seen = receipts(conn, partition)
        end = topic.end_offset(partition)
        highest = max(seen) if seen else -1

        confirmed = -1
        while confirmed + 1 in seen:
            confirmed += 1

        pending: list[Pending] = []
        for missing in (o for o in range(confirmed + 1, highest + 1) if o not in seen):
            record = topic.fetch(partition, missing)
            if record is None:
                reason = "topic has no message at this offset"
                evidence = "no stored message"
            else:
                reason = "no durable acceptance receipt"
                evidence = (
                    f"acceptance table has no row for ({partition},{missing}); "
                    f"newer offset {highest} in this partition does have one"
                )
            pending.append(Pending(missing, reason, evidence))

        tail: tuple[int, int] | None = None
        if end >= 0 and end > highest:
            tail = (highest + 1, end + 1)

        plans.append(
            PartitionPlan(partition, confirmed, highest, pending, tail)
        )
    return plans


def total_plan_reads(plans: list[PartitionPlan]) -> int:
    return sum(plan.read_offsets for plan in plans)


def recover_partition(
    conn: sqlite3.Connection,
    topic: LocalTopic,
    plan: PartitionPlan,
    generation: int,
    meter: ReadMeter,
    worker: str = "recovery",
) -> dict[str, object]:
    """Recover one partition from its own plan, without touching the others."""
    partition = plan.partition
    ledger = Ledger(conn, topic, generation, worker)
    if plan.pending:
        ledger.record_gap(
            partition,
            plan.pending[0].offset,
            f"{len(plan.pending)} pending record(s) with no acceptance receipt",
        )
    for item in plan.pending:
        record = topic.read(partition, item.offset, meter)
        if record is None:
            continue
        _, event = record
        ledger.accept(partition, item.offset, event, generation)
    if plan.tail:
        start, stop = plan.tail
        offset = start
        while offset < stop:
            batch_stop = min(offset + 100, stop)
            for inner in range(offset, batch_stop):
                record = topic.read(partition, inner, meter)
                if record is None:
                    continue
                _, event = record
                ledger.accept(partition, inner, event, generation)
            ledger.conn.commit()
            offset = batch_stop
    ledger.reconcile_contiguous(partition, generation)
    contiguous = conn.execute(
        "SELECT contiguous FROM positions WHERE partition = ?", (partition,)
    ).fetchone()[0]
    return {
        "partition": partition,
        "confirmed_through_after": contiguous,
        "before": plan.as_dict(),
    }


def recover(
    conn: sqlite3.Connection,
    topic: LocalTopic,
    generation: int,
    meter: ReadMeter,
) -> dict[str, object]:
    """Execute every partition plan and return per-partition evidence."""
    plans = build_plans(conn, topic)
    outcome: list[dict[str, object]] = []
    for plan in plans:
        outcome.append(
            recover_partition(conn, topic, plan, generation, meter)
        )
    return {"plans": [p.as_dict() for p in plans], "outcome": outcome}
