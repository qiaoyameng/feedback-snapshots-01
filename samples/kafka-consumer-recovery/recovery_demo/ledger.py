"""Consumer progress bookkeeping and durable acceptance.

Two independent credentials are modelled explicitly:

* The **position credential** (``positions``) records how far the consumer has
  consumed.  It is the Kafka offset-commit analogue and is fenced by the
  current assignment generation.
* The **acceptance credential** (``acceptances``) is written only after the
  business database has committed the operation.  It is the authority recovery
  trusts.

``max_ledger`` keeps the legacy behaviour under diagnosis: it stores only the
highest acknowledged offset and treats every lower offset as successful, even
when the acceptance table has a hole.
"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from dataclasses import dataclass

from cloudevents.core.base import BaseCloudEvent

from .broker import FencedError, LocalTopic
from .topic import CORRECTION_TYPE

ACCEPTED = "ACCEPTED"
AUTHORIZED = "AUTHORIZED_CORRECTION"
UNAUTHORIZED = "REJECTED_UNAUTHORIZED_CORRECTION"


def event_digest(event: BaseCloudEvent) -> str:
    source = "\x00".join(
        (
            event.get_id(),
            str(event.get_extension("bizseq")),
            str(event.get_extension("revision")),
            str(event.get_data()),
        )
    )
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


@dataclass
class AcceptanceResult:
    status: str
    partition: int
    offset: int
    reason: str | None = None


class Ledger:
    """Progress for one worker assignment generation."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        topic: LocalTopic,
        generation: int,
        worker: str,
        assigned_generation: int | None = None,
    ) -> None:
        self.conn = conn
        self.topic = topic
        self.generation = generation
        self.worker = worker
        self.assigned_generation = (
            generation if assigned_generation is None else assigned_generation
        )

    # -- authoritative acceptance --------------------------------------
    def accept(
        self,
        partition: int,
        offset: int,
        event: BaseCloudEvent,
        generation: int | None = None,
        commit: bool = True,
    ) -> AcceptanceResult:
        gen = self.generation if generation is None else generation
        current = self._current_generation(partition)
        if gen < current:
            self.conn.execute(
                "INSERT OR REPLACE INTO fence_events VALUES (?, ?, ?, ?, ?, ?)",
                (partition, gen, offset, self.worker, current, time.time()),
            )
            self.conn.commit()
            raise FencedError(
                f"partition {partition}: write at offset {offset} from generation "
                f"{gen} fenced by {current}"
            )
        status, reason = self._classify(event)
        digest = event_digest(event)

        if status == UNAUTHORIZED:
            self.conn.execute(
                "INSERT OR REPLACE INTO rejections VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    partition,
                    offset,
                    event.get_id(),
                    digest,
                    str(event.get_extension("subject") or ""),
                    reason,
                    time.time(),
                ),
            )
            if commit:
                self.conn.commit()
            return AcceptanceResult(status, partition, offset, reason)

        known = self.conn.execute(
            "SELECT digest FROM acceptances WHERE partition = ? AND offset = ?",
            (partition, offset),
        ).fetchone()
        if known is not None and known[0] == digest:
            return AcceptanceResult(ACCEPTED, partition, offset, "already accepted")

        bizkey = str(event.get_extension("subject") or "")
        self.conn.execute(
            """
            INSERT INTO acceptances
                (partition, generation, offset, event_id, bizkey, revision,
                 amount, basedon, digest, accepted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(partition, offset) DO UPDATE SET
                generation = excluded.generation,
                event_id = excluded.event_id,
                bizkey = excluded.bizkey,
                revision = excluded.revision,
                amount = excluded.amount,
                basedon = excluded.basedon,
                digest = excluded.digest,
                accepted_at = excluded.accepted_at
            """,
            (
                partition,
                gen,
                offset,
                event.get_id(),
                bizkey,
                _int_ext(event, "revision"),
                _amount(event),
                event.get_extension("basedon"),
                digest,
                time.time(),
            ),
        )
        self._apply_business(event, bizkey)
        if commit:
            self.conn.commit()
        return AcceptanceResult(status, partition, offset, reason)

    def _apply_business(self, event: BaseCloudEvent, bizkey: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO business VALUES (?, ?, ?, ?, ?, ?)",
            (
                bizkey,
                event.get_id(),
                _int_ext(event, "revision"),
                _amount(event),
                event.get_extension("basedon"),
                time.time(),
            ),
        )

    @staticmethod
    def _classify(event: BaseCloudEvent) -> tuple[str, str | None]:
        if event.get_type() != CORRECTION_TYPE:
            return ACCEPTED, None
        bizkey = str(event.get_extension("subject") or "")
        token = event.get_extension("authorization")
        based_on = event.get_extension("basedon")
        expected = f"auth-{bizkey}-v1"
        if token != expected:
            return (
                UNAUTHORIZED,
                f"authorization token does not match business identity {bizkey}",
            )
        if not based_on:
            return UNAUTHORIZED, "correction has no basedon event"
        return AUTHORIZED, None

    # -- positions: contiguous acknowledgement, fenced -----------------
    def reconcile_contiguous(
        self, partition: int, generation: int | None = None
    ) -> int:
        gen = self.generation if generation is None else generation
        current = self._current_generation(partition)
        if gen < current:
            raise FencedError(
                f"partition {partition}: generation {gen} fenced by {current}"
            )
        settled = {
            row[0]
            for row in self.conn.execute(
                """
                SELECT offset FROM acceptances WHERE partition = ?
                UNION
                SELECT offset FROM rejections WHERE partition = ?
                """,
                (partition, partition),
            )
        }
        row = self.conn.execute(
            "SELECT contiguous FROM positions WHERE partition = ?", (partition,)
        ).fetchone()
        contiguous = row[0] if row is not None else -1
        while contiguous + 1 in settled:
            contiguous += 1
        self.conn.execute(
            """
            INSERT INTO positions VALUES (?, ?, ?, ?)
            ON CONFLICT(partition) DO UPDATE SET
                generation = excluded.generation,
                contiguous = excluded.contiguous,
                updated_at = excluded.updated_at
            """,
            (partition, gen, contiguous, time.time()),
        )
        self.conn.commit()
        return contiguous

    def record_gap(self, partition: int, offset: int, reason: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO gaps VALUES (?, ?, ?)",
            (partition, offset, reason),
        )
        self.conn.commit()

    def acknowledge(
        self,
        partition: int,
        offset: int,
        generation: int | None = None,
    ) -> int:
        """Apply a delayed offset acknowledgement.

        A modern acknowledgement is fenced by the topic's assignment
        generation; a late message from a superseded worker cannot move a
        partition.  The legacy max-only ledger ignores the fence entirely.
        """
        gen = self.generation if generation is None else generation
        current = self._current_generation(partition)
        if gen < current:
            self.conn.execute(
                "INSERT OR REPLACE INTO fence_events VALUES (?, ?, ?, ?, ?, ?)",
                (partition, gen, offset, self.worker, current, time.time()),
            )
            self.conn.commit()
            raise FencedError(
                f"partition {partition}: generation {gen} fenced by {current}"
            )
        self.reconcile_contiguous(partition, gen)
        return gen

    def _current_generation(self, partition: int) -> int:
        # The durable position ledger records the last generation that
        # successfully advanced a partition, so a worker whose assignment has
        # been superseded is fenced even if in-memory assignment metadata was
        # never persisted (as happens when a broker reassignment is lost).
        row = self.conn.execute(
            "SELECT generation FROM positions WHERE partition = ?", (partition,)
        ).fetchone()
        ledger_generation = int(row[0]) if row is not None else 0
        metadata = self.topic.assignment_generation(partition)
        return max(metadata, ledger_generation, self.assigned_generation)

    # -- legacy buggy path --------------------------------------------
    def legacy_ack_max(self, partition: int, offset: int, gen: int | None = None) -> None:
        """Advance the old ledger using only the maximum acknowledged offset."""
        generation = self.generation if gen is None else gen
        current = self.conn.execute(
            "SELECT max_offset FROM max_ledger WHERE partition = ?", (partition,)
        ).fetchone()
        if current is None or offset > current[0]:
            self.conn.execute(
                "INSERT OR REPLACE INTO max_ledger VALUES (?, ?, ?, ?)",
                (partition, offset, generation, time.time()),
            )
            self.conn.commit()


def _int_ext(event: BaseCloudEvent, name: str) -> int:
    value = event.get_extension(name)
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _amount(event: BaseCloudEvent) -> int:
    data = event.get_data()
    if isinstance(data, dict):
        try:
            return int(data.get("amount", 0))
        except (TypeError, ValueError):
            return 0
    return 0
