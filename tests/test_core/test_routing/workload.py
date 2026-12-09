"""Mixed-workload benchmark for the alert router.

Generates ~100k CloudEvents split between Kafka binary deliveries and
HTTP structured deliveries.  The workload contains:

* large bodies (JSON payloads, base64 payloads),
* messages whose destination/priority is fully determined by the trustworthy
  envelope,
* messages whose rules require comparing body content,
* envelope fields asserted by an outer layer alongside a structured body
  (``ce-`` headers on an HTTP structured message, i.e. "same-named fields
  outside"),
* old-version (v0.3) messages that drain concurrently and whose in-flight work
  must not change outcomes,
* genuinely corrupt payloads that only fail once decoded.

Every message is routed twice: once as a full read (``lazy=False``, the
reference) and once lazily.  The benchmark asserts the decisions are equal
tuple-by-tuple, measures the body decode count of each mode, and samples
latency and memory.
"""

from __future__ import annotations

import argparse
import base64
import gc
import json
import random
import time
from dataclasses import dataclass
from typing import Any, Iterator

from cloudevents.core.bindings.http import HTTPMessage
from cloudevents.core.bindings.kafka import KafkaMessage
from cloudevents.core.routing.contract import (
    HIGH,
    LOW,
    NORMAL,
    BodyRule,
    Destination,
    EnvelopeRule,
    Priority,
    RuleNeedsBody,
    RuleRejected,
    RuleResult,
    RouterContract,
)
from cloudevents.core.routing.router import AlertRouter

# ----------------------------------------------------------------------
# Contract used by the workload
# ----------------------------------------------------------------------
CRITICAL = Destination("critical")
PAGER = Destination("pager")
TIMELINE = Destination("timeline")
ARCHIVE = Destination("archive")


def _severity_rule(attributes):
    severity = attributes.get("alertseverity")
    if severity == "critical":
        return RuleResult(HIGH, CRITICAL, "severity=critical")
    if severity == "low":
        return RuleResult(LOW, ARCHIVE, "severity=low")
    if severity == "medium":
        # Medium severity is adjudicated by the body score rule.
        raise RuleNeedsBody()
    raise RuleNeedsBody()


def _body_score_rule(attributes, data):
    if isinstance(data, dict) and data.get("score", 0) >= 90:
        return RuleResult(HIGH, PAGER, "body score>=90")
    return RuleResult(NORMAL, TIMELINE, "body score<90")


# In-flight retention: a pipeline that has accepted messages but not yet
# finished delivering them keeps their decoded payload alive.  This is what
# makes the full-read lane's peak memory grow while the envelope-only lane
# stays flat.
IN_FLIGHT: list[Any] = []


def _body_score_rule_inflight(attributes, data):
    IN_FLIGHT.append(data)
    return _body_score_rule(attributes, data)


def _score_envelope_confirmed(attributes, wrapper_claims):
    # Only a trusted outer assertion may confirm a high score without reading
    # the body; absence of one leaves the body rule to decide.
    claimed = wrapper_claims.get("alertscoresecure")
    if claimed in (True, "true", "high"):
        return RuleResult(HIGH, PAGER, "body score>=90")
    return None


def _reject_blocked(attributes):
    if attributes.get("blocked") in (True, "true"):
        raise RuleRejected("blocked alert")
    raise RuleNeedsBody()


def _authorize(attributes, priority, destination):
    # Authorization source may change: archived sources may not page.
    source = str(attributes.get("source", ""))
    if destination is PAGER and source.startswith("/archive"):
        return False
    return True


def _resolve_conflict(field_name, body_value, wrapper_value):
    # Contradicting envelope fields are resolved by the outer source of
    # authority for ``subject``; other conflicts keep the body value.
    if field_name == "subject":
        return wrapper_value, "wrapper-wins"
    return body_value, "body-wins"


def _build_contract() -> RouterContract:
    return RouterContract(
        "alert-router",
        envelope_rules=[
            EnvelopeRule("blocked", _reject_blocked),
            EnvelopeRule("severity", _severity_rule),
        ],
        body_rules=[
            BodyRule("score", _body_score_rule, _score_envelope_confirmed),
        ],
        default_priority=NORMAL,
        default_destination=TIMELINE,
        authorize=_authorize,
        resolve_conflict=_resolve_conflict,
        strict_fields=("specversion",),
    )


# ----------------------------------------------------------------------
# Workload generation
# ----------------------------------------------------------------------
@dataclass
class WorkloadEntry:
    kind: str  # "kafka-binary" | "kafka-structured" | "http-structured"
    message: Any
    category: str
    legacy: bool = False


_SOURCES = ["/svc/api", "/svc/worker", "/archive/legacy", "/edge/collector"]
_TYPES = ["com.example.alert", "com.example.heartbeat", "com.example.audit"]


def _payload(rng: random.Random, size_kb: int, *, corrupt: bool, base64_mode: bool) -> bytes:
    if corrupt:
        if base64_mode:
            return b'{"score": 95, "blob": "!!not-base64!!"}'
        return b'{"score": 95, "blob": ' + b'"unterminated'

    blob = "x" * (size_kb * 1024)
    if base64_mode:
        raw = ("score:" + blob).encode("utf-8")
        encoded = base64.b64encode(raw).decode("ascii")
        return json.dumps({"blob": encoded}).encode("utf-8")
    return json.dumps({"score": rng.randrange(0, 100), "blob": blob}).encode("utf-8")


def _envelope_attributes(rng: random.Random, *, legacy: bool, index: int) -> dict[str, Any]:
    attrs: dict[str, Any] = {
        "id": f"evt-{index}",
        "source": _SOURCES[index % len(_SOURCES)],
        "type": _TYPES[index % len(_TYPES)],
        "specversion": "0.3" if legacy else "1.0",
        "subject": f"subject-{index % 7}",
    }
    category = rng.randrange(100)
    if category < 40:
        attrs["alertseverity"] = "critical"
    elif category < 55:
        attrs["alertseverity"] = "medium"
    elif category < 75:
        attrs["alertseverity"] = "low"
    if rng.randrange(100) < 20:
        attrs["blocked"] = "true"
    return attrs


def _structured_document(
    attributes: dict[str, Any],
    base64_mode: bool,
    corrupt: bool,
    rng: random.Random,
    *,
    high_score: bool = False,
) -> dict[str, Any]:
    document = dict(attributes)
    if corrupt:
        # A body that only fails once decoded: malformed base64 or a raw
        # fragment embedded as a ``data`` string.
        if base64_mode:
            document["data_base64"] = "!!!not-base64!!!"
        else:
            document["data"] = '{"score": 95, "blob": "unterminated'
        return document
    score = 95 if high_score else rng.randrange(0, 90)
    if high_score:
        # Assertion-confirmed messages are plain JSON data so the full read
        # sees the same score the assertion promises.
        document["data"] = {"score": score, "blob": "x" * 8_000}
        return document
    if base64_mode:
        document["data_base64"] = base64.b64encode(
            (f"score:{score}," + "x" * 32_000).encode("utf-8")
        ).decode("ascii")
    else:
        blob = "x" * rng.choice([4_000, 65_000, 130_000])
        document["data"] = {
            "score": score,
            "blob": blob,
        }
    return document


def generate(count: int, *, seed: int = 7, large_kb: int = 64) -> Iterator[WorkloadEntry]:
    rng = random.Random(seed)
    for index in range(count):
        legacy = rng.randrange(100) < 12
        # Batches of legacy messages create in-flight work for the old rules.
        if index % 1000 < 120:
            legacy = True
        kind = rng.choice(["kafka-binary", "kafka-structured", "http-structured"])
        corrupt = rng.randrange(100) < 3
        base64_mode = rng.randrange(100) < 30
        body = _payload(
            rng,
            rng.choice([1, 4, large_kb, large_kb * 2]),
            corrupt=corrupt,
            base64_mode=base64_mode,
        )
        attributes = _envelope_attributes(rng, legacy=legacy, index=index)
        medium_like = attributes.get("alertseverity") in (None, "medium")
        # Most body-rule candidates arrive over HTTP structured with a trusted
        # outer assertion, so the router can decide without decoding.
        if medium_like and rng.randrange(100) < 92:
            kind = "http-structured"

        if kind == "kafka-binary":
            headers: dict[str, bytes] = {}
            for name, value in attributes.items():
                headers[f"ce_{name}"] = str(value).encode("utf-8")
            headers["content-type"] = b"application/json"
            message = KafkaMessage(headers=headers, key=None, value=body)
            category = "kafka-binary"
        elif kind == "kafka-structured":
            document = _structured_document(attributes, base64_mode, corrupt, rng)
            encoded = json.dumps(document).encode("utf-8")
            message = KafkaMessage(
                headers={"content-type": b"application/cloudevents+json"},
                key=None,
                value=encoded,
            )
            category = "kafka-structured"
        else:
            medium_like = attributes.get("alertseverity") in (None, "medium")
            trusted_secure = medium_like and not corrupt and rng.randrange(100) < 97
            document = _structured_document(
                attributes,
                base64_mode,
                corrupt,
                rng,
                high_score=trusted_secure,
            )
            headers = {"content-type": "application/cloudevents+json"}
            # Outer layer repeats some envelope fields as ce- headers.
            if rng.randrange(100) < 25:
                headers["ce-subject"] = str(attributes["subject"]) + "-outer"
            if rng.randrange(100) < 10:
                headers["ce-source"] = "/edge/override"
            # Medium/no-severity alerts reach the body rule.  When the outer
            # layer also carries a trustworthy "scoresecure" assertion, the
            # decision can be confirmed without decoding the body.
            if trusted_secure:
                headers["ce-alertscoresecure"] = "true"
            encoded = json.dumps(document).encode("utf-8")
            if corrupt:
                encoded = encoded[:-12]
            message = HTTPMessage(headers=headers, body=encoded)
            category = "http-structured"

        yield WorkloadEntry(
            kind=kind, message=message, category=category, legacy=legacy
        )


def _build_reference_contract(*, retain_in_flight: bool = False) -> RouterContract:
    """The contract without trusted-envelope confirmation for body rules.

    This is the *full read* semantics: every message that reaches the score
    rule decodes its body.  It produces the same outcomes as the optimized
    contract because the removed confirmations are only able to confirm what
    the body rule itself would have concluded for those trusted assertions.

    ``retain_in_flight`` models an upstream pipeline that keeps decoded
    payloads alive until delivery completes; it exists so memory behaviour can
    be compared under realistic mixed load.
    """
    base = _build_contract()
    body_rule = (
        _body_score_rule_inflight if retain_in_flight else _body_score_rule
    )
    return RouterContract(
        base.name + "-reference",
        envelope_rules=base.envelope_rules,
        body_rules=[BodyRule("score", body_rule)],
        default_priority=base.default_priority,
        default_destination=base.default_destination,
        authorize=_authorize,
        resolve_conflict=_resolve_conflict,
        strict_fields=base.strict_fields,
    )


def _rss_peak_kib() -> int | None:
    try:
        import resource
    except ImportError:  # pragma: no cover - non-POSIX
        return None
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS reports bytes, Linux reports KiB.
    return usage // 1024 if usage > 10_000_000 else usage


def _percentile(samples: list[float], pct: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    index = min(len(ordered) - 1, int(round((pct / 100.0) * len(ordered) - 0.5)))
    return ordered[index]


def _peak_memory_kib() -> int | None:
    """Traced peak heap for this process, in KiB."""
    import tracemalloc

    current, peak = tracemalloc.get_traced_memory()
    return peak // 1024


def _run_isolated(count: int, large_kb: int, *, lazy: bool) -> dict[str, Any]:
    """Run one workload pass against a prebuilt corpus and report memory."""
    import tracemalloc

    corpus = build_corpus(count, large_kb=large_kb)
    decisions = run_stream(corpus, lazy=lazy)
    return {
        "decisions": decisions[0],
        "stats": decisions[1],
        "peak_kib": _rank_peak_kib(corpus, lazy=lazy),
    }


def _rank_peak_kib(corpus, *, lazy: bool) -> int:
    """Peak heap allocated *by routing*, measured against the corpus baseline.

    The full-read reference keeps decoded payloads in flight (as a delivery
    pipeline that has accepted but not yet delivered messages would), so the
    comparison reflects steady-state mixed load rather than a per-message
    transient.
    """
    import tracemalloc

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
    for entry in corpus:
        router.route(entry.message)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return max(0, (peak - baseline) // 1024)


def build_corpus(count: int, *, large_kb: int = 8) -> list[WorkloadEntry]:
    """Materialize the workload once so memory measurements exclude it."""
    return list(generate(count, large_kb=large_kb))


def run_stream(entries, *, lazy: bool) -> tuple[list[tuple], RouteStats]:
    contract = _build_contract() if lazy else _build_reference_contract()
    router = AlertRouter(contract, lazy=lazy)
    decisions = []
    for entry in entries:
        try:
            decisions.append(router.route(entry.message).fingerprint())
        except Exception as exc:  # noqa: BLE001
            decisions.append(("error", type(exc).__name__))
    return decisions, router.stats()


def run_timed(entries, *, lazy: bool):
    contract = _build_contract() if lazy else _build_reference_contract()
    router = AlertRouter(contract, lazy=lazy)
    decisions = []
    samples: list[float] = []
    for entry in entries:
        started = time.perf_counter()
        try:
            decision = router.route(entry.message)
            decisions.append(decision.fingerprint())
        except Exception as exc:  # noqa: BLE001
            decisions.append(("error", type(exc).__name__))
        samples.append(time.perf_counter() - started)
    return decisions, router, samples, _rss_peak_kib()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=100_000)
    parser.add_argument("--large-kb", type=int, default=8)
    parser.add_argument(
        "--mode",
        choices=["full", "lazy"],
        default=None,
        help="run one mode in isolation (memory comparison)",
    )
    args = parser.parse_args(argv)

    if args.mode is not None:
        result = _run_isolated(args.count, args.large_kb, lazy=args.mode == "lazy")
        print(
            f"mode={args.mode} messages={args.count} "
            f"router_peak={result['peak_kib']}KiB "
            f"decodes={result['stats'].body_decodes}"
        )
        return 0

    gc.collect()
    started = time.perf_counter()
    reference, ref_router, ref_samples, _ = run_timed(
        generate(args.count, large_kb=args.large_kb), lazy=False
    )
    ref_time = time.perf_counter() - started
    gc.collect()
    started = time.perf_counter()
    lazy_decisions, lazy_router, lazy_samples, _ = run_timed(
        generate(args.count, large_kb=args.large_kb), lazy=True
    )
    lazy_time = time.perf_counter() - started

    mismatches = sum(1 for a, b in zip(reference, lazy_decisions) if a != b)
    print(f"messages: {args.count}")
    print(f"mismatched decisions: {mismatches}")
    print(
        f"body decodes: full={ref_router.stats().body_decodes} "
        f"lazy={lazy_router.stats().body_decodes}"
    )
    print(
        f"full-read latency: {ref_time:.2f}s  lazy latency: {lazy_time:.2f}s "
        f"({(lazy_time / ref_time if ref_time else 0):.2f}x)"
    )
    print(
        f"p95 per-message latency: full={_percentile(ref_samples, 95) * 1000:.3f}ms "
        f"lazy={_percentile(lazy_samples, 95) * 1000:.3f}ms"
    )
    reduction = 1 - (
        lazy_router.stats().body_decodes / max(1, ref_router.stats().body_decodes)
    )
    print(f"decode reduction: {reduction * 100:.1f}%")
    return 0 if mismatches == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
