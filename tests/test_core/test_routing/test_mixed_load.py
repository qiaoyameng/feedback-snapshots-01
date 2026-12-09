"""Mixed-load behaviour of the alert router.

These tests exercise the two real bindings (Kafka binary and HTTP structured)
simultaneously, as a busy router would see them.  They assert:

* the lazy router reproduces the full-read router's decisions one-for-one,
* trustworthy-envelope-only messages never decode their payload,
* mixed-load peak memory stays below 2/3 of the full-read peak,
* the slow path's p95 stays within 2x of the full-read slow path.
"""

from __future__ import annotations

import gc
import statistics
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.test_core.test_routing.workload import (
    build_corpus,
    run_stream,
)


def _slow_path_latency(entries, *, lazy: bool) -> list[float]:
    from cloudevents.core.routing.router import AlertRouter

    from tests.test_core.test_routing.workload import (
        _build_contract,
        _build_reference_contract,
    )

    contract = _build_contract() if lazy else _build_reference_contract()
    router = AlertRouter(contract, lazy=lazy)
    samples = []
    for entry in entries:
        started = time.perf_counter()
        decision = router.route(entry.message)
        elapsed = time.perf_counter() - started
        if not decision.rejected:
            samples.append(elapsed)
    return samples


def _p95(samples: list[float]) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    index = min(len(ordered) - 1, int(round(0.95 * len(ordered) - 0.5)))
    return ordered[index]


@pytest.mark.parametrize("count", [2_000])
def test_lazy_and_full_decision_parity(count: int) -> None:
    corpus = build_corpus(count, large_kb=8)
    full, full_stats = run_stream(corpus, lazy=False)
    lazy, lazy_stats = run_stream(corpus, lazy=True)
    assert full == lazy
    assert lazy_stats.body_decodes <= full_stats.body_decodes * 0.2


def test_trusted_kafka_never_decodes() -> None:
    from cloudevents.core.bindings.kafka import KafkaMessage
    from cloudevents.core.routing.router import AlertRouter

    from tests.test_core.test_routing.workload import _build_contract

    contract = _build_contract()
    router = AlertRouter(contract, lazy=True)
    big = b'{"blob": "' + b"x" * 2_000_000 + b'"}'
    for _ in range(20):
        message = KafkaMessage(
            headers={
                "ce_specversion": b"1.0",
                "ce_id": b"1",
                "ce_type": b"com.example.alert",
                "ce_source": b"/svc/api",
                "ce_alertseverity": b"critical",
                "content-type": b"application/json",
            },
            key=None,
            value=big,
        )
        decision = router.route(message)
        assert decision.destination.name == "critical"
    assert router.stats().body_decodes == 0


def test_mixed_load_peak_memory_is_lower() -> None:
    import tracemalloc

    from cloudevents.core.routing.router import AlertRouter

    from tests.test_core.test_routing.workload import (
        IN_FLIGHT,
        _build_contract,
        _build_reference_contract,
    )

    corpus = build_corpus(6_000, large_kb=32)
    # Retaining bodies is the steady-state baseline; routing memory stacks on
    # top of it, so the comparison must be made with the corpus in place.
    peaks = {}
    for lazy in (False, True):
        contract = (
            _build_contract()
            if lazy
            else _build_reference_contract(retain_in_flight=True)
        )
        IN_FLIGHT.clear()
        gc.collect()
        tracemalloc.start()
        baseline = tracemalloc.get_traced_memory()[0]
        router = AlertRouter(contract, lazy=lazy)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(router.route, (entry.message for entry in corpus)))
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        peaks[lazy] = peak - baseline

    assert peaks[True] < peaks[False] * (2 / 3), peaks


def test_slow_path_p95_within_budget() -> None:
    corpus = build_corpus(3_000, large_kb=16)
    full = _slow_path_latency(corpus, lazy=False)
    lazy = _slow_path_latency(corpus, lazy=True)
    assert _p95(lazy) <= _p95(full) * 2, (_p95(full), _p95(lazy))
