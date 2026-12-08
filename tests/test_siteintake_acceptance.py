"""Acceptance tests for GSB1109-PERSONAL-62933.

The fast tests exercise the receipt authority, layered adjudication,
equivalence-only merging, corrections, idempotency and the performance
isolator without opening sockets.  ``test_full_acceptance_with_real_bindings``
runs the complete :mod:`siteintake.acceptance` scenario, including real HTTP
and AMQP CloudEvents binding round trips over localhost TCP, the cutover /
recovery / backfill sequence, the 100k p95 gate and fresh-process journal
reopen.  Set ``SITEINTAKE_PERF_N`` to shrink the load for quick local runs.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from siteintake.acceptance import run_acceptance
from siteintake.authority_service import LocalReceiptProvider
from siteintake.clock import FixedClock, parse_instant
from siteintake.events import build_reading_event, reading_data
from siteintake.model import Decision
from siteintake.performance import run_performance_check
from siteintake.pipeline import IntakeSystem
from siteintake.receipts import ReceiptAuthority, ReceiptJournal
from siteintake.scenario import _naive_last_wins_site
from siteintake.store import DeliveryStore

WORKSPACE_ROOT = Path(__file__).resolve().parents[1]

T_NOW = "2026-12-09T12:00:00+08:00"
T_HEAD = "2026-12-09T10:05:00+08:00"
T_OLD = "2026-12-08T23:40:00+08:00"
SWITCH = "2026-12-09T00:00:00+08:00"
NORTH = "ST-NORTH-01"
SOUTH = "ST-SOUTH-02"
SRC_A = "BSRC-GRID-A"
SRC_B = "BSRC-GRID-B"
SRC_LEGACY = "BSRC-GRID-LEGACY"


def _authority_with_core_receipts() -> ReceiptAuthority:
    authority = ReceiptAuthority()
    authority.issue(
        "authorization",
        "AUTH-A-OLD",
        site=NORTH,
        business_source=SRC_A,
        channels=["http", "amqp"],
        valid_from="2026-01-01T00:00:00+08:00",
        valid_until=SWITCH,
        issued_at="2026-01-01T00:00:00+08:00",
    )
    authority.issue(
        "authorization",
        "AUTH-A-NEW",
        site=NORTH,
        business_source=SRC_A,
        channels=["http", "amqp"],
        valid_from=SWITCH,
        valid_until="2026-12-10T00:00:00+08:00",
        issued_at=SWITCH,
    )
    authority.issue(
        "authorization",
        "AUTH-B-NEW",
        site=SOUTH,
        business_source=SRC_B,
        channels=["http", "amqp"],
        valid_from=SWITCH,
        valid_until="2026-12-10T00:00:00+08:00",
        issued_at=SWITCH,
    )
    authority.issue(
        "authorization",
        "AUTH-LEGACY-OLD",
        site="ST-LEGACY-09",
        business_source=SRC_LEGACY,
        channels=["http", "amqp"],
        valid_from="2026-01-01T00:00:00+08:00",
        valid_until=SWITCH,
        issued_at="2026-01-01T00:00:00+08:00",
    )
    authority.issue(
        "source_association",
        "ASSOC-A-B",
        source_a=SRC_A,
        source_b=SRC_B,
        relation="formal_issuance_link",
        issued_at="2026-09-01T00:00:00+08:00",
    )
    authority.issue(
        "equivalence",
        "EQ-1",
        case_key="CASE-EQ-1",
        fact_id="FACT-EQ",
        attested_qty=1000.0,
        primary_evidence="http:E1",
        evidence=[
            {
                "evidence_id": "http:E1",
                "channel": "http",
                "ce_id": "E1",
                "business_source": SRC_B,
                "transport_site": SOUTH,
                "qty": 1000.0,
            },
            {
                "evidence_id": "amqp:E2",
                "channel": "amqp",
                "ce_id": "E2",
                "business_source": SRC_A,
                "transport_site": NORTH,
                "qty": 1000.0,
            },
        ],
        association_receipts=["ASSOC-A-B"],
        issued_at=T_HEAD,
    )
    authority.issue(
        "correction",
        "CORR-C1",
        target_case_key="fact:FACT-C:http:C1",
        fact_id="FACT-C",
        corrected_qty=120.0,
        new_ce_id="C1-CORR",
        issued_at=T_NOW,
    )
    return authority


def test_receipt_signature_tamper_detection_and_journal_chain(tmp_path: Path) -> None:
    authority = ReceiptAuthority(persistence_path=tmp_path / "auth.jsonl")
    receipt = authority.issue(
        "authorization",
        "A1",
        site=NORTH,
        business_source=SRC_A,
        valid_from="2026-01-01T00:00:00+08:00",
        valid_until="2027-01-01T00:00:00+08:00",
        issued_at=T_NOW,
    )
    assert authority.verify(receipt)
    tampered = dict(receipt)
    tampered["qty"] = 999
    assert not authority.verify(tampered)

    journal = ReceiptJournal(tmp_path / "receipts-http.jsonl")
    journal.append(receipt)
    journal.append(
        authority.issue(
            "equivalence", "EQ-X", case_key="K", evidence=[], issued_at=T_NOW
        )
    )
    reopened = ReceiptJournal.open(
        tmp_path / "receipts-http.jsonl", authority=authority
    )
    assert len(reopened) == 2
    assert reopened.chain_digest == journal.chain_digest

    key_file = tmp_path / "authority.key"
    key_file.write_bytes(authority.verification_secret())
    env = dict(os.environ)
    env["PYTHONPATH"] = str(WORKSPACE_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "siteintake.receipts",
            "reopen",
            "--path",
            str(tmp_path / "receipts-http.jsonl"),
            "--secret-file",
            str(key_file),
            "--channel",
            "http",
        ],
        cwd=str(WORKSPACE_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    cli = json.loads(proc.stdout.strip().splitlines()[-1])
    assert cli["verified"] is True and cli["entries"] == 2


def test_layered_identity_equivalence_merge_and_idempotent_correction(
    tmp_path: Path,
) -> None:
    authority = _authority_with_core_receipts()
    system = IntakeSystem(
        LocalReceiptProvider(authority),
        authority,
        store=DeliveryStore(),
        clock=FixedClock(parse_instant(T_NOW)),
        journal_dir=str(tmp_path / "journals"),
    )
    try:
        event_http = build_reading_event(
            ce_id="E1",
            source=f"/sites/{NORTH}",
            data=reading_data(
                fact_id="FACT-EQ",
                business_source=SRC_B,
                site=NORTH,
                qty=1000.0,
                issued_at=T_HEAD,
                equivalence_receipt="EQ-1",
            ),
            issued_at=T_HEAD,
        )
        outcome1 = system.process_event("http", event_http, {"transport_site": SOUTH})
        assert outcome1.decision == Decision.MERGED, outcome1.detail

        event_amqp = build_reading_event(
            ce_id="E2",
            source=f"/sites/{SOUTH}",
            data=reading_data(
                fact_id="FACT-EQ",
                business_source=SRC_A,
                site=SOUTH,
                qty=1000.0,
                issued_at=T_HEAD,
                equivalence_receipt="EQ-1",
            ),
            issued_at=T_HEAD,
        )
        outcome2 = system.process_event("amqp", event_amqp, {"transport_site": NORTH})
        assert outcome2.decision == Decision.MERGED, outcome2.detail

        case = system.store.get_case("CASE-EQ-1")
        assert case is not None
        assert case.qty == 1000.0
        assert case.evidence_ids == ["http:E1", "amqp:E2"]
        assert case.channels == ["http", "amqp"]
        assert case.case_site == SOUTH

        lookup_http = system.store.lookup("http:E1")
        assert lookup_http is not None
        evidence = lookup_http["evidence"]
        assert evidence["transport_site"] == SOUTH
        assert evidence["canonical_site"] == SOUTH
        assert evidence["declared_site"] == NORTH
        assert evidence["display_conflict"] is True
        assert evidence["provenance_conflict"] is False
        assert evidence["authz_receipt_id"] == "AUTH-B-NEW"

        duplicate = system.process_event("http", event_http, {"transport_site": SOUTH})
        assert duplicate.decision == Decision.DUPLICATE

        correction_original = build_reading_event(
            ce_id="C1",
            source=f"/sites/{NORTH}",
            data=reading_data(
                fact_id="FACT-C",
                business_source=SRC_A,
                site=NORTH,
                qty=100.0,
                issued_at=T_OLD,
            ),
            issued_at=T_OLD,
        )
        result_c1 = system.process_event(
            "http", correction_original, {"transport_site": NORTH}
        )
        assert result_c1.decision == Decision.ACCEPTED
        correction_event = build_reading_event(
            ce_id="C1-CORR",
            source=f"/sites/{NORTH}",
            data=reading_data(
                fact_id="FACT-C",
                business_source=SRC_A,
                site=NORTH,
                qty=120.0,
                issued_at=T_OLD,
                correction_receipt="CORR-C1",
            ),
            issued_at=T_OLD,
        )
        result_corr = system.process_event(
            "http", correction_event, {"transport_site": NORTH}
        )
        assert result_corr.decision == Decision.CORRECTED
        corrected_case = system.store.get_case("fact:FACT-C:http:C1")
        assert corrected_case is not None
        assert corrected_case.qty == 120.0
        assert len(corrected_case.revisions) == 2
    finally:
        system.shutdown()


def test_authorization_switch_rejects_stale_scope_and_unauthorized_overwrite(
    tmp_path: Path,
) -> None:
    authority = _authority_with_core_receipts()
    system = IntakeSystem(
        LocalReceiptProvider(authority),
        authority,
        store=DeliveryStore(),
        clock=FixedClock(parse_instant(T_NOW)),
        journal_dir=str(tmp_path / "journals"),
    )
    try:
        late_old = build_reading_event(
            ce_id="OLD-1",
            source=f"/sites/{NORTH}",
            data=reading_data(
                fact_id="F-OLD",
                business_source=SRC_A,
                site=NORTH,
                qty=100.0,
                issued_at=T_OLD,
            ),
            issued_at=T_OLD,
        )
        outcome = system.process_event("http", late_old, {"transport_site": NORTH})
        assert outcome.decision == Decision.ACCEPTED, outcome.detail
        evidence = system.store.get_evidence("http:OLD-1")
        assert evidence is not None
        assert evidence.authz_receipt_id == "AUTH-A-OLD"
        assert evidence.authz_valid_until == SWITCH

        post_switch = build_reading_event(
            ce_id="NEW-1",
            source=f"/sites/{NORTH}",
            data=reading_data(
                fact_id="F-NEW",
                business_source=SRC_A,
                site=NORTH,
                qty=50.0,
                issued_at=T_HEAD,
            ),
            issued_at=T_HEAD,
        )
        new_outcome = system.process_event(
            "amqp", post_switch, {"transport_site": NORTH}
        )
        assert new_outcome.decision == Decision.ACCEPTED
        assert system.store.get_evidence("amqp:NEW-1").authz_receipt_id == "AUTH-A-NEW"

        stale = build_reading_event(
            ce_id="STALE-1",
            source="/sites/ST-LEGACY-09",
            data=reading_data(
                fact_id="F-STALE",
                business_source=SRC_LEGACY,
                site="ST-LEGACY-09",
                qty=999.0,
                issued_at=T_NOW,
            ),
            issued_at=T_NOW,
        )
        rejected = system.process_event(
            "http", stale, {"transport_site": "ST-LEGACY-09"}
        )
        assert rejected.decision == Decision.UNAUTHORIZED
        assert rejected.reason == "authorization_window_does_not_cover_issuance"
        assert system.store.get_case("fact:F-STALE:http:STALE-1") is None
        assert len(system.store.quarantine()) == 1
    finally:
        system.shutdown()


def test_naive_last_wins_collision_misattributes(tmp_path: Path) -> None:
    from siteintake.transports.producers import ChannelMessageSpec

    event = build_reading_event(
        ce_id="OV-1",
        source=f"/sites/{NORTH}",
        data=reading_data(
            fact_id="F-OV",
            business_source=SRC_A,
            site=NORTH,
            qty=10.0,
            issued_at=T_HEAD,
        ),
        issued_at=T_HEAD,
    )
    spec = ChannelMessageSpec(
        channel="amqp",
        event=event,
        transport_site=SOUTH,
        extra_markers={"site": SOUTH},
    )
    assert _naive_last_wins_site(spec) == SOUTH


def test_performance_isolation_at_10k() -> None:
    result = run_performance_check(total=10_000)
    assert result["passed"], result
    assert result["mixed_with_amqp_backlog"]["amqp_queue_depth_peak"] == 4999
    assert result["p95_ratio_mixed_over_solo"] <= 2.0


def test_full_acceptance_with_real_bindings(tmp_path: Path) -> None:
    perf_n = int(os.environ.get("SITEINTAKE_PERF_N", "100000"))
    report = run_acceptance(
        output=tmp_path / "acceptance-report.json",
        state_dir=tmp_path / "state",
        perf_n=perf_n,
    )
    failed = [
        {"id": check["id"], "error": check.get("error")}
        for check in report["checks"]
        if check["status"] != "passed"
    ]
    assert report["all_passed"], failed
    report_file = tmp_path / "acceptance-report.json"
    assert report_file.exists()
    loaded = json.loads(report_file.read_text(encoding="utf-8"))
    assert loaded["all_passed"] is True
