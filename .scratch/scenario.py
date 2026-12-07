"""Deterministic stand-in for the two-ticket-collector scenario.

Policy under test (from the prompt):
  * A 429 pauses *new starts* under the token from response-receipt time
    until receipt_time + Retry-After.
  * Requests already in flight are allowed to finish.
  * The gate is token-scoped, so it is shared by tasks A and B.

python-gitlab itself has no token-scoped gate: its Retry object lives inside
one http_request() call.  This stand-in therefore models the collector-level
gate, while check_library.py measures what stock python-gitlab does.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

TOKEN = "shared-token"


def page_hash(ids: list[str]) -> str | None:
    if not ids:
        return None
    return hashlib.sha256(",".join(ids).encode()).hexdigest()[:12]


@dataclass
class Gate:
    deadline: float = 0.0
    events: list[dict[str, Any]] = field(default_factory=list)

    def defer(self, at: float, retry_after: int, task: str, cursor: str) -> None:
        new = at + retry_after
        if new > self.deadline:
            self.deadline = new
        self.events.append(
            {
                "kind": "gate.defer",
                "t": at,
                "token": TOKEN,
                "task": task,
                "cursor": cursor,
                "retry_after": retry_after,
                "deadline": self.deadline,
            }
        )

    def request_start(self, at: float, task: str, cursor: str, attempt: int) -> float:
        """Return the actual start time for a new request."""
        if at >= self.deadline:
            self.events.append(
                {
                    "kind": "gate.allow",
                    "t": at,
                    "token": TOKEN,
                    "task": task,
                    "cursor": cursor,
                    "attempt": attempt,
                    "deadline": self.deadline,
                }
            )
            return at
        self.events.append(
            {
                "kind": "gate.block",
                "t": at,
                "token": TOKEN,
                "task": task,
                "cursor": cursor,
                "attempt": attempt,
                "deadline": self.deadline,
                "resume_at": self.deadline,
            }
        )
        return self.deadline

    def in_flight_landing(self, at: float, task: str, cursor: str) -> None:
        self.events.append(
            {
                "kind": "gate.in_flight",
                "t": at,
                "token": TOKEN,
                "task": task,
                "cursor": cursor,
                "note": "sent before the 429; allowed to finish, does not grant a new start",
                "deadline": self.deadline,
            }
        )


class Run:
    def __init__(self, variant: str, transient_retry: bool = True) -> None:
        self.variant = variant
        self.transient_retry = transient_retry
        self.gate = Gate()
        self.comm: list[dict[str, Any]] = []
        self.txn: list[dict[str, Any]] = []
        self.seq = 0
        self.durable = {"A": "a0", "B": "b1"}

    def send(
        self,
        *,
        task: str,
        cursor: str,
        start_at: float,
        latency: float,
        status: int,
        ids: list[str] | None = None,
        successor: str | None = None,
        retry_after: int | None = None,
        attempt: int = 1,
    ) -> str:
        self.seq += 1
        rid = f"{task}-{self.seq}"
        ids = ids or []
        rec = {
            "kind": "comm",
            "request_id": rid,
            "task": task,
            "token": TOKEN,
            "cursor": cursor,
            "attempt": attempt,
            "t_send": round(start_at, 3),
            "t_recv": round(start_at + latency, 3),
            "status": status,
            "retry_after": retry_after,
            "body_items": len(ids),
            "body_ids": ids,
            "page_hash": page_hash(ids),
            "successor": successor,
            "disposition": (
                "429-no-page"
                if status == 429
                else "503-no-page"
                if status == 503
                else "empty-terminal"
                if status == 200 and not ids and successor is None
                else "empty-with-successor"
                if status == 200 and not ids
                else "non-empty-page"
                if status == 200
                else "error"
            ),
        }
        self.comm.append(rec)
        return rid

    def transaction(
        self,
        *,
        task: str,
        cursor: str,
        request_id: str,
        ids: list[str],
        begin: float,
        end: float,
        outcome: str,
        durable_after: str | None,
    ) -> str:
        tid = f"tx-{task}-{len(self.txn) + 1}"
        self.txn.append(
            {
                "kind": "txn",
                "txn_id": tid,
                "task": task,
                "cursor": cursor,
                "request_id": request_id,
                "page_hash": page_hash(ids),
                "items": ids,
                "t_begin": round(begin, 3),
                "t_end": round(end, 3),
                "outcome": outcome,
                "durable": outcome == "commit",
                "durable_cursor_after": durable_after,
            }
        )
        if outcome == "commit":
            self.durable[task] = durable_after
        return tid

    def run(self) -> None:
        with_successor = self.variant == "with-successor"

        # ---- t=-0.2: B's b1 was sent before A's 429 was received. ----
        rid_b1 = self.send(
            task="B",
            cursor="b1",
            start_at=-0.2,
            latency=1.2,
            status=200,
            ids=["B-1", "B-2"],
            successor="b2",
        )
        # It is in flight across the 429 receipt at t=0 and lands at t=1.
        self.gate.in_flight_landing(1.0, "B", "b1")
        self.transaction(
            task="B",
            cursor="b1",
            request_id=rid_b1,
            ids=["B-1", "B-2"],
            begin=1.0,
            end=1.05,
            outcome="commit",
            durable_after="b2",
        )

        # ---- t=0: A gets 429, Retry-After=4. ----
        rid_a1 = self.send(
            task="A",
            cursor="a0",
            start_at=0.0,
            latency=0.0,
            status=429,
            retry_after=4,
            attempt=1,
        )
        self.gate.defer(0.0, 4, "A", "a0")

        # A's own retry is a new start and must wait too.
        a_retry = self.gate.request_start(0.0, "A", "a0", attempt=2)

        # ---- t=1.05: B wants to start b2; token gate holds it to t=4. ----
        b2_want = 1.05
        b2_start = self.gate.request_start(b2_want, "B", "b2", attempt=1)

        # ---- t=4.0: A's gated retry gets 503. ----
        rid_a2 = self.send(
            task="A",
            cursor="a0",
            start_at=a_retry,
            latency=0.0,
            status=503,
            attempt=2,
        )

        # Actual library policy: same http_request() call, so the 429 already
        # incremented cur_retries to 1; a transient 503 sleeps 2**1*0.1 = 0.2 s.
        # Without retry_transient_errors, the 503 is raised instead.
        if self.transient_retry:
            a_ok_start = self.gate.request_start(4.0 + 0.2, "A", "a0", attempt=3)
        else:
            a_ok_start = None

        # ---- t=4.0: B starts b2. Empty page, successor b3 (or none). ----
        rid_b2 = self.send(
            task="B",
            cursor="b2",
            start_at=b2_start,
            latency=0.0,
            status=200,
            ids=[],
            successor="b3" if with_successor else None,
        )
        # An empty page is a successful page: its cursor advance is its own
        # transaction (0 ticket rows).
        self.transaction(
            task="B",
            cursor="b2",
            request_id=rid_b2,
            ids=[],
            begin=4.0,
            end=4.05,
            outcome="commit",
            durable_after="b3" if with_successor else None,
        )

        # ---- t=4.2: A's retry returns a non-empty page with successor a2. ----
        if a_ok_start is not None:
            rid_a3 = self.send(
                task="A",
                cursor="a0",
                start_at=a_ok_start,
                latency=0.0,
                status=200,
                ids=["A-1", "A-2"],
                successor="a2",
                attempt=3,
            )
            self.transaction(
                task="A",
                cursor="a0",
                request_id=rid_a3,
                ids=["A-1", "A-2"],
                begin=a_ok_start,
                end=a_ok_start + 0.1,
                outcome="rollback",
                durable_after="a0",
            )

        # ---- t=4.1..4.2: B follows b3 and only then finishes. ----
        if with_successor:
            b3_start = self.gate.request_start(4.05, "B", "b3", attempt=1)
            rid_b3 = self.send(
                task="B",
                cursor="b3",
                start_at=b3_start,
                latency=0.0,
                status=200,
                ids=["B-3"],
                successor=None,
            )
            self.transaction(
                task="B",
                cursor="b3",
                request_id=rid_b3,
                ids=["B-3"],
                begin=b3_start,
                end=b3_start + 0.1,
                outcome="commit",
                durable_after=None,
            )

    def cold_start(self, at: float) -> list[dict[str, Any]]:
        self.gate.request_start(at, "A", self.durable["A"], attempt=1)
        out = [
            {
                "kind": "cold_start",
                "task": "A",
                "t": at,
                "resume_cursor": self.durable["A"],
                "reason": "a0/a1/a2 are not durable: the a0 transaction rolled back",
            },
            {
                "kind": "cold_start",
                "task": "B",
                "t": at,
                "resume_cursor": self.durable["B"],
                "reason": (
                    "b3 committed; task is finished"
                    if self.variant == "with-successor"
                    else "b2 was a 200-empty terminal page; do not resend it"
                ),
            },
        ]
        return out


def emit(name: str, run: Run) -> None:
    run.run()
    print(f"=== {name} ===")
    for row in run.comm:
        print(json.dumps(row, ensure_ascii=False, sort_keys=True))
    for row in run.gate.events:
        print(json.dumps(row, ensure_ascii=False, sort_keys=True))
    for row in run.txn:
        print(json.dumps(row, ensure_ascii=False, sort_keys=True))
    for row in run.cold_start(10.0):
        print(json.dumps(row, ensure_ascii=False, sort_keys=True))
    print()


if __name__ == "__main__":
    emit("variant 1: b2 empty WITH successor b3", Run("with-successor"))
    emit("variant 2: b2 empty WITHOUT successor", Run("no-successor"))
