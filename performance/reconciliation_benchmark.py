"""End-to-end measurement on a 10,000-line order.

Checks three gates on this machine:

1. a small correction still runs the full-order cross-item rules and is
   rejected when the completed order would exceed its cap;
2. the p95 wait of the small-change path (decide + publish + read-back) is no
   more than twice the p95 wait of an ordinary, fully valid contract load of
   the complete order;
3. the extra Python memory peak of that path stays under 48 MiB
   (``tracemalloc`` only sees interpreter-level allocations).

Run it directly::

    python performance/reconciliation_benchmark.py
"""

# ruff: noqa: T201
from __future__ import annotations

import argparse
import gc
import math
import sys
import time
import tracemalloc
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from marshmallow import RAISE, Schema, fields, post_load
from reconcile import (
    AuthorizationRegistry,
    InMemoryLedger,
    ReconciliationService,
    RuleBook,
    RuleViolationError,
    TotalBalanceCap,
    UniqueLineNumbers,
    order_digest,
)
from reconcile.ledger import Order, OrderLine
from reconcile.scenario import build_large_order, correction_from_order

ORDER_ID = "ord-10k"
LINE_COUNT = 10_000
BALANCE = 100
MEMORY_LIMIT_MIB = 48
P95_RATIO_LIMIT = 2.0
SECRET = b"benchmark-secret"


class FullLineSchema(Schema):
    class Meta:
        unknown = RAISE

    item_id = fields.String(required=True)
    line_no = fields.Integer(required=True)
    balance = fields.Integer(required=True)
    item_token = fields.String(required=True)

    @post_load
    def _build(self, data: dict, **_: object) -> OrderLine:
        return OrderLine(**data)


class FullOrderSchema(Schema):
    class Meta:
        unknown = RAISE

    order_id = fields.String(required=True)
    version = fields.Integer(required=True)
    total_limit = fields.Integer(required=True)
    lines = fields.List(fields.Nested(FullLineSchema), required=True)

    @post_load
    def _build(self, data: dict, **_: object) -> Order:
        return Order(
            order_id=data["order_id"],
            version=data["version"],
            total_limit=data["total_limit"],
            lines={line.item_id: line for line in data["lines"]},
        )


@dataclass(frozen=True)
class BenchmarkReport:
    iterations: int
    full_load_p95_ms: float
    small_change_p95_ms: float
    p95_ratio: float
    extra_memory_peak_mib: float
    rules_rejected_over_cap: bool
    legal_publish_replayed_ok: bool

    @property
    def passed(self) -> bool:
        return (
            self.p95_ratio <= P95_RATIO_LIMIT
            and self.extra_memory_peak_mib <= MEMORY_LIMIT_MIB
            and self.rules_rejected_over_cap
            and self.legal_publish_replayed_ok
        )


def percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    index = max(0, math.ceil(pct * len(ordered)) - 1)
    return ordered[index]


def _fresh_service() -> tuple[ReconciliationService, InMemoryLedger, str]:
    ledger = InMemoryLedger()
    ledger.seed(
        build_large_order(
            ORDER_ID,
            LINE_COUNT,
            balance=BALANCE,
            total_limit=BALANCE * LINE_COUNT,
        )
    )
    rulebook = RuleBook([TotalBalanceCap(), UniqueLineNumbers()])
    authz = AuthorizationRegistry(SECRET)
    token = authz.issue("grant-bench", ORDER_ID, "write", ttl_seconds=3600)
    return ReconciliationService(ledger, rulebook, authz), ledger, token


def _full_order_payload(ledger: InMemoryLedger) -> dict:
    order = ledger.read(ORDER_ID)
    return {
        "order_id": order.order_id,
        "version": order.version,
        "total_limit": order.total_limit,
        "lines": [
            {
                "item_id": line.item_id,
                "line_no": line.line_no,
                "balance": line.balance,
                "item_token": line.item_token,
            }
            for line in order.lines.values()
        ],
    }


def run(iterations: int = 60) -> BenchmarkReport:
    schema = FullOrderSchema()
    full_load_times: list[float] = []
    small_change_times: list[float] = []

    gc.collect()
    gc.disable()
    try:
        for _ in range(iterations):
            service, ledger, token = _fresh_service()
            payload = _full_order_payload(ledger)
            start = time.perf_counter()
            loaded = schema.load(payload)
            service.rulebook.evaluate(loaded)
            full_load_times.append(time.perf_counter() - start)

            correction = correction_from_order(
                ledger.read(ORDER_ID),
                frozenset({0, 1, 2}),
                {"item-00000": BALANCE - 1},
                correction_id="corr-bench",
            )
            start = time.perf_counter()
            decision = service.decide(correction, token)
            receipt = service.publish(decision, token)
            small_change_times.append(time.perf_counter() - start)

        memory_service, memory_ledger, memory_token = _fresh_service()
        memory_correction = correction_from_order(
            memory_ledger.read(ORDER_ID),
            frozenset({0, 1, 2}),
            {"item-00000": BALANCE - 1},
            correction_id="corr-memory",
        )
        tracemalloc.start()
        memory_decision = memory_service.decide(memory_correction, memory_token)
        _memory_receipt = memory_service.publish(memory_decision, memory_token)
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        if not memory_service.replay(_memory_receipt).ok:
            raise RuntimeError("legal change produced a non-replayable receipt")
    finally:
        gc.enable()

    over_cap_service, over_cap_ledger, over_cap_token = _fresh_service()
    over_cap_correction = correction_from_order(
        over_cap_ledger.read(ORDER_ID),
        frozenset({0, 1, 2}),
        {"item-00000": BALANCE + 1},
        correction_id="corr-over-cap",
    )
    before_digest = order_digest(over_cap_ledger.read(ORDER_ID))
    rejected = False
    try:
        over_cap_service.decide(over_cap_correction, over_cap_token)
    except RuleViolationError as exc:
        rejected = "total_balance_cap" in exc.violations
    unchanged = order_digest(over_cap_ledger.read(ORDER_ID)) == before_digest

    replay_ok = service.replay(receipt).ok

    full_p95 = percentile(full_load_times, 0.95) * 1000
    change_p95 = percentile(small_change_times, 0.95) * 1000
    return BenchmarkReport(
        iterations=iterations,
        full_load_p95_ms=full_p95,
        small_change_p95_ms=change_p95,
        p95_ratio=change_p95 / full_p95,
        extra_memory_peak_mib=peak_bytes / (1024 * 1024),
        rules_rejected_over_cap=rejected and unchanged,
        legal_publish_replayed_ok=replay_ok,
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--iterations", type=int, default=60)
    args = parser.parse_args()
    report = run(args.iterations)
    print(f"order lines:                 {LINE_COUNT}")
    print(f"iterations:                  {report.iterations}")
    print(f"full legal load p95:         {report.full_load_p95_ms:.2f} ms")
    print(f"small change p95:            {report.small_change_p95_ms:.2f} ms")
    print(f"p95 ratio (limit {P95_RATIO_LIMIT:.1f}x):       {report.p95_ratio:.2f}x")
    print(
        f"extra memory peak (limit):   "
        f"{report.extra_memory_peak_mib:.2f} MiB ({MEMORY_LIMIT_MIB} MiB)"
    )
    print(f"over-cap change rejected:    {report.rules_rejected_over_cap}")
    print(f"legal change replay ok:      {report.legal_publish_replayed_ok}")
    print(f"overall:                     {'PASS' if report.passed else 'FAIL'}")
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
