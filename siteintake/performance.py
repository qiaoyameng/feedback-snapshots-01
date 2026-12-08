"""100k mixed-load isolation benchmark for the two intake channels."""

from __future__ import annotations

import math
import statistics
import tempfile
import time
from dataclasses import replace
from typing import Any

from cloudevents.core.bindings import amqp as amqp_binding
from cloudevents.core.bindings import http as http_binding
from cloudevents.core.formats.json import JSONFormat
from siteintake.authority_service import LocalReceiptProvider
from siteintake.clock import FixedClock, parse_instant
from siteintake.events import build_reading_event, reading_data
from siteintake.model import WireItem
from siteintake.pipeline import IntakeSystem
from siteintake.receipts import ReceiptAuthority

SCENARIO_CLOCK = "2026-12-09T12:00:00+08:00"
PERF_SITE = {"http": "ST-PERF-NORTH", "amqp": "ST-PERF-SOUTH"}
PERF_SOURCE = {"http": "BSRC-PERF-HTTP", "amqp": "BSRC-PERF-AMQP"}


def percentile(values: list[float], percent: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = (percent / 100.0) * len(ordered)
    index = max(0, min(len(ordered) - 1, math.ceil(rank) - 1))
    return ordered[index]


def _perf_authority() -> ReceiptAuthority:
    authority = ReceiptAuthority()
    for channel in ("http", "amqp"):
        authority.issue(
            "authorization",
            f"AUTH-PERF-{channel.upper()}",
            site=PERF_SITE[channel],
            business_source=PERF_SOURCE[channel],
            channels=[channel],
            valid_from="2026-01-01T00:00:00+08:00",
            valid_until="2027-01-01T00:00:00+08:00",
            issued_at="2026-01-01T00:00:00+08:00",
        )
    return authority


def _build_dtos(channel: str, count: int) -> list[Any]:
    """Pre-encode ``count`` real binding DTOs through the SDK converters."""

    dtos: list[Any] = []
    event_format = JSONFormat()
    site = PERF_SITE[channel]
    source = PERF_SOURCE[channel]
    for index in range(count):
        ce_id = f"PERF-{channel.upper()}-{index:06d}"
        data = reading_data(
            fact_id=f"F-PERF-{channel}-{index:06d}",
            business_source=source,
            site=site,
            qty=1.0 + (index % 100) / 100.0,
            issued_at=SCENARIO_CLOCK,
        )
        event = build_reading_event(
            ce_id=ce_id,
            source=f"/sites/{site}",
            data=data,
            issued_at=SCENARIO_CLOCK,
        )
        if channel == "http":
            dto = http_binding.to_binary(event, event_format)
            headers = dict(dto.headers)
            headers["X-Transport-Site"] = site
            dto = replace(dto, headers=headers)
        else:
            dto = amqp_binding.to_binary(event, event_format)
            properties = dict(dto.application_properties)
            properties["transport_site"] = site
            dto = replace(dto, application_properties=properties)
        dtos.append(dto)
    return dtos


def _markers_for(channel: str, dto: Any) -> dict[str, str]:
    if channel == "http":
        return {"transport_site": str(dto.headers.get("X-Transport-Site", ""))}
    return {"transport_site": str(dto.application_properties.get("transport_site", ""))}


def _warmup(system: IntakeSystem) -> None:
    authority = system.authority
    warm_event = build_reading_event(
        ce_id="PERF-WARMUP-000000",
        source="/sites/ST-PERF-NORTH",
        data=reading_data(
            fact_id="F-PERF-WARMUP",
            business_source=PERF_SOURCE["http"],
            site=PERF_SITE["http"],
            qty=1.0,
            issued_at=SCENARIO_CLOCK,
        ),
        issued_at=SCENARIO_CLOCK,
    )
    dto = http_binding.to_binary(warm_event, JSONFormat())
    item = WireItem(
        channel="http",
        dto=dto,
        markers={"transport_site": PERF_SITE["http"]},
        enqueued_perf=time.perf_counter(),
    )
    system.process_wire(item)


def _run_phase(*, mixed: bool, per_channel: int) -> dict[str, Any]:
    authority = _perf_authority()
    provider = LocalReceiptProvider(authority)
    journal_dir = tempfile.mkdtemp(prefix="siteintake-perf-journals-")
    clock = FixedClock(parse_instant(SCENARIO_CLOCK))
    system = IntakeSystem(provider, authority, clock=clock, journal_dir=journal_dir)
    try:
        http_dtos = _build_dtos("http", per_channel)
        amqp_dtos = _build_dtos("amqp", per_channel) if mixed else []

        _warmup(system)
        system.latency_ms["http"].clear()
        system.processed_counts["http"] = 0

        if mixed:
            system.pause_channel("amqp")

        start = time.perf_counter()
        for dto in http_dtos:
            system.submit("http", dto, _markers_for("http", dto))
        http_enqueue_done = time.perf_counter()
        for dto in amqp_dtos:
            system.submit("amqp", dto, _markers_for("amqp", dto))
        amqp_enqueue_done = time.perf_counter()

        system.wait_drained("http", timeout=300)
        http_drain_done = time.perf_counter()
        amqp_depth_peak = system.queue_depth("amqp") if mixed else 0

        if mixed:
            system.resume_channel("amqp")
            system.wait_drained("amqp", timeout=300)
        all_drain_done = time.perf_counter()

        http_samples = list(system.latency_ms["http"])
        amqp_samples = list(system.latency_ms["amqp"])
        http_service = list(system.service_latency_ms["http"])
        amqp_service = list(system.service_latency_ms["amqp"])
        summary = system.store.ledger_summary()
        return {
            "http_processed": system.processed_counts["http"],
            "amqp_processed": system.processed_counts["amqp"],
            "http_p95_ms": round(percentile(http_samples, 95), 4),
            "http_p50_ms": round(percentile(http_samples, 50), 4),
            "http_p99_ms": round(percentile(http_samples, 99), 4),
            "http_mean_ms": round(statistics.fmean(http_samples), 4)
            if http_samples
            else 0.0,
            "http_service_p95_ms": round(percentile(http_service, 95), 4),
            "amqp_service_p95_ms": round(percentile(amqp_service, 95), 4),
            "amqp_p95_ms": round(percentile(amqp_samples, 95), 4),
            "amqp_queue_depth_peak": amqp_depth_peak,
            "http_enqueue_ms": round((http_enqueue_done - start) * 1000, 2),
            "amqp_enqueue_ms": round((amqp_enqueue_done - http_enqueue_done) * 1000, 2),
            "http_drain_ms": round((http_drain_done - start) * 1000, 2),
            "all_drain_ms": round((all_drain_done - start) * 1000, 2),
            "store_cases": summary["case_count"],
            "store_evidence": summary["evidence_count"],
        }
    finally:
        system.shutdown()


def run_performance_check(total: int = 100_000) -> dict[str, Any]:
    per_channel = total // 2
    solo = _run_phase(mixed=False, per_channel=per_channel)
    mixed = _run_phase(mixed=True, per_channel=per_channel)
    ratio = (
        mixed["http_p95_ms"] / solo["http_p95_ms"]
        if solo["http_p95_ms"] > 0
        else float("inf")
    )
    service_ratio = (
        mixed["http_service_p95_ms"] / solo["http_service_p95_ms"]
        if solo["http_service_p95_ms"] > 0
        else float("inf")
    )
    passed = (
        ratio <= 2.0
        and mixed["http_processed"] == per_channel
        and mixed["amqp_processed"] == per_channel
    )
    return {
        "total_messages": total,
        "per_channel": per_channel,
        "solo_http": solo,
        "mixed_with_amqp_backlog": mixed,
        "p95_ratio_mixed_over_solo": round(ratio, 3),
        "service_p95_ratio_mixed_over_solo": round(service_ratio, 3),
        "limit_ratio": 2.0,
        "passed": passed,
        "criterion": (
            "continuously available HTTP channel p95 intake latency (enqueue to commit) "
            "with the AMQP channel backlogged must not exceed 2x its solo p95 on the same "
            "machine; per-message service p95 is reported as the isolation cross-check"
        ),
    }
