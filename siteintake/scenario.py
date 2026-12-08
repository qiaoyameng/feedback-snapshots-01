"""End-to-end acceptance scenario for GSB1109-PERSONAL-62933.

The scenario drives two REAL CloudEvents binding round trips (HTTP over a
localhost TCP server, AMQP through the SDK AMQP binding over a TCP framed
loopback), verifies receipts against a real external issuance HTTP service,
and exercises every clause of the task brief:

* layered lookup of channel / actual transport site / business source /
  applicable authorization;
* formal-equivalence-only merging with no duplicate quantity;
* authorization scope switch with late old issuances;
* same-name transport attribute overwrite defense and unauthorized
  overwrite rejection;
* cutting either channel, continuing on the other, recovery plus concurrent
  corrected-old backfill with idempotent delivery and no cross-site mixing;
* 100k mixed-load p95 isolation;
* independent reopen of both channel receipt journals (fresh processes).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from siteintake.authority_service import (
    ExternalReceiptService,
    HttpReceiptProvider,
    LocalReceiptProvider,
)
from siteintake.clock import FixedClock, parse_instant
from siteintake.events import build_reading_event, reading_data
from siteintake.performance import run_performance_check
from siteintake.pipeline import IntakeSystem
from siteintake.receipts import ReceiptAuthority, ReceiptJournal
from siteintake.store import DeliveryStore
from siteintake.transports import (
    AmqpChannelRuntime,
    AmqpCloudProducer,
    ChannelMessageSpec,
    ChannelUnavailable,
    HttpChannelRuntime,
    HttpCloudProducer,
    ReliableChannelSender,
)

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent

T_NOW = "2026-12-09T12:00:00+08:00"
T_HEAD = "2026-12-09T10:05:00+08:00"
T_NEW = "2026-12-09T08:00:00+08:00"
T_OLD = "2026-12-08T23:40:00+08:00"
SWITCH_AT = "2026-12-09T00:00:00+08:00"

NORTH = "ST-NORTH-01"
SOUTH = "ST-SOUTH-02"
LEGACY_SITE = "ST-LEGACY-09"
SRC_A = "BSRC-GRID-A"
SRC_B = "BSRC-GRID-B"
SRC_LEGACY = "BSRC-GRID-LEGACY"

OLD_WINDOW = ("2026-01-01T00:00:00+08:00", SWITCH_AT)
NEW_WINDOW = (SWITCH_AT, "2026-12-10T00:00:00+08:00")


@dataclass
class Check:
    id: str
    name: str
    status: str = "pending"
    detail: Any = None
    error: str | None = None
    traceback: str | None = None


class ScenarioRunner:
    def __init__(
        self, state_dir: Path, perf_n: int = 100_000, run_perf: bool = True
    ) -> None:
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.journal_dir = state_dir / "journals"
        self.journal_dir.mkdir(parents=True, exist_ok=True)
        self.perf_n = perf_n
        self.run_perf = run_perf
        self.checks: list[Check] = []
        self.artifacts: dict[str, Any] = {}

        self.authority = ReceiptAuthority(
            persistence_path=state_dir / "authority-receipts.jsonl",
        )
        (state_dir / "authority.key").write_bytes(self.authority.verification_secret())
        self.receipt_service: ExternalReceiptService | None = None
        self.http_provider: HttpReceiptProvider | None = None
        self.system: IntakeSystem | None = None
        self.http_runtime: HttpChannelRuntime | None = None
        self.amqp_runtime: AmqpChannelRuntime | None = None
        self.http_producer: HttpCloudProducer | None = None
        self.amqp_producer: AmqpCloudProducer | None = None

    # ------------------------------------------------------------- check infra
    def check(self, check_id: str, name: str, fn: Callable[[], Any]) -> Any:
        check = Check(id=check_id, name=name)
        self.checks.append(check)
        started = time.perf_counter()
        try:
            detail = fn()
            check.status = "passed"
            check.detail = detail
        except Exception as exc:  # noqa: BLE001
            check.status = "failed"
            check.error = f"{type(exc).__name__}: {exc}"
            check.traceback = traceback.format_exc()
        check.detail = check.detail if check.status == "passed" else check.detail
        if isinstance(check.detail, dict):
            check.detail = {
                **check.detail,
                "_duration_ms": round((time.perf_counter() - started) * 1000, 1),
            }
        return check.detail if check.status == "passed" else None

    def seed_receipts(self) -> None:
        authority = self.authority
        authority.issue(
            "authorization",
            "AUTH-NORTH-OLD",
            site=NORTH,
            business_source=SRC_A,
            channels=["http", "amqp"],
            valid_from=OLD_WINDOW[0],
            valid_until=OLD_WINDOW[1],
            issued_at="2026-01-01T00:00:00+08:00",
            scope="daily-scope-before-switch",
        )
        authority.issue(
            "authorization",
            "AUTH-NORTH-NEW",
            site=NORTH,
            business_source=SRC_A,
            channels=["http", "amqp"],
            valid_from=NEW_WINDOW[0],
            valid_until=NEW_WINDOW[1],
            issued_at=SWITCH_AT,
            scope="daily-scope-after-switch",
        )
        authority.issue(
            "authorization",
            "AUTH-SOUTH-OLD",
            site=SOUTH,
            business_source=SRC_B,
            channels=["http", "amqp"],
            valid_from=OLD_WINDOW[0],
            valid_until=OLD_WINDOW[1],
            issued_at="2026-01-01T00:00:00+08:00",
        )
        authority.issue(
            "authorization",
            "AUTH-SOUTH-NEW",
            site=SOUTH,
            business_source=SRC_B,
            channels=["http", "amqp"],
            valid_from=NEW_WINDOW[0],
            valid_until=NEW_WINDOW[1],
            issued_at=SWITCH_AT,
        )
        authority.issue(
            "authorization",
            "AUTH-LEGACY-OLD",
            site=LEGACY_SITE,
            business_source=SRC_LEGACY,
            channels=["http", "amqp"],
            valid_from=OLD_WINDOW[0],
            valid_until=OLD_WINDOW[1],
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
            "EQ-FACT-1001",
            case_key="CASE-EQ-FACT-1001",
            fact_id="FACT-1001",
            attested_qty=1000.0,
            primary_evidence="http:CE-EQ-HTTP-1",
            evidence=[
                {
                    "evidence_id": "http:CE-EQ-HTTP-1",
                    "channel": "http",
                    "ce_id": "CE-EQ-HTTP-1",
                    "business_source": SRC_B,
                    "transport_site": SOUTH,
                    "qty": 1000.0,
                },
                {
                    "evidence_id": "amqp:CE-EQ-AMQP-1",
                    "channel": "amqp",
                    "ce_id": "CE-EQ-AMQP-1",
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
            "CORR-H-OLD-1",
            target_case_key="fact:FACT-OLD-1:http:H-OLD-1",
            fact_id="FACT-OLD-1",
            corrected_qty=120.0,
            new_ce_id="H-OLD-1-CORR",
            issued_at=T_NOW,
            reason="corrected old issuance after channel recovery",
        )
        authority.issue(
            "correction",
            "CORR-A-OLD-1",
            target_case_key="fact:FACT-OLD-A:amqp:A-OLD-1",
            fact_id="FACT-OLD-A",
            corrected_qty=260.0,
            new_ce_id="A-OLD-1-CORR",
            issued_at=T_NOW,
            reason="corrected old issuance after channel recovery",
        )

    def start_components(self) -> None:
        self.receipt_service = ExternalReceiptService(self.authority).start()
        self.http_provider = HttpReceiptProvider(self.receipt_service.base_url)
        self.system = IntakeSystem(
            self.http_provider,
            self.authority,
            store=DeliveryStore(),
            clock=FixedClock(parse_instant(T_NOW)),
            journal_dir=str(self.journal_dir),
        )
        self.http_runtime = HttpChannelRuntime(self.system).start()
        self.amqp_runtime = AmqpChannelRuntime(self.system).start()
        self.http_producer = HttpCloudProducer(self.http_runtime)
        self.amqp_producer = AmqpCloudProducer(self.amqp_runtime)

    def stop_components(self) -> None:
        try:
            if self.http_runtime is not None:
                self.http_runtime.stop()
            if self.amqp_runtime is not None:
                self.amqp_runtime.stop()
            if self.system is not None:
                self.system.shutdown()
            if self.receipt_service is not None:
                self.receipt_service.stop()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------- message I/O
    def spec(
        self,
        channel: str,
        *,
        ce_id: str,
        fact_id: str,
        business_source: str,
        display_site: str,
        qty: float,
        issued_at: str,
        transport_site: str | None,
        source_path_site: str | None = None,
        equivalence_receipt: str | None = None,
        correction_receipt: str | None = None,
        extra_data: dict[str, Any] | None = None,
        extra_markers: dict[str, str] | None = None,
        label: str | None = None,
    ) -> ChannelMessageSpec:
        source = f"/sites/{source_path_site or display_site}"
        data = reading_data(
            fact_id=fact_id,
            business_source=business_source,
            site=display_site,
            qty=qty,
            issued_at=issued_at,
            equivalence_receipt=equivalence_receipt,
            correction_receipt=correction_receipt,
            extra=extra_data,
        )
        event = build_reading_event(
            ce_id=ce_id, source=source, data=data, issued_at=issued_at
        )
        return ChannelMessageSpec(
            channel=channel,
            event=event,
            transport_site=transport_site,
            extra_markers=extra_markers or {},
            label=label or ce_id,
        )

    def send(self, spec: ChannelMessageSpec) -> dict[str, Any]:
        if spec.channel == "http":
            assert self.http_producer is not None
            return self.http_producer.send_spec(spec)
        assert self.amqp_producer is not None
        return self.amqp_producer.send_spec(spec)

    def wait_evidence(self, evidence_id: str, timeout: float = 20.0) -> dict[str, Any]:
        assert self.system is not None
        evidence = self.system.wait_evidence(evidence_id, timeout=timeout)
        if evidence is None:
            raise AssertionError(f"evidence not ingested: {evidence_id}")
        lookup = self.system.store.lookup(evidence_id)
        assert lookup is not None
        return lookup

    # ------------------------------------------------------------- all checks
    def run(self) -> dict[str, Any]:
        self.seed_receipts()
        self.start_components()
        try:
            self.check_a_headline_roundtrips()
            self.check_b_equivalence_gate()
            self.check_c_switch_and_late_old()
            self.check_d_same_name_overwrite_batch()
            self.check_e_unauthorized_overwrite()
            self.check_f_cutover_recovery_backfill()
            self.check_g_master_ledger_invariants()
            if self.run_perf:
                self.check_h_performance()
            self.check_i_receipt_journal_reopen()
        finally:
            self.stop_components()

        report = {
            "task": "GSB1109-PERSONAL-62933",
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "state_dir": str(self.state_dir),
            "all_passed": all(check.status == "passed" for check in self.checks),
            "checks": [asdict(check) for check in self.checks],
            "artifacts": self.artifacts,
        }
        return report

    # ------------------------------------------------- A: two real round trips
    def check_a_headline_roundtrips(self) -> None:
        def scenario() -> dict[str, Any]:
            assert self.http_producer and self.amqp_producer and self.system
            e1 = self.spec(
                "http",
                ce_id="CE-EQ-HTTP-1",
                fact_id="FACT-1001",
                business_source=SRC_B,
                display_site=NORTH,
                qty=1000.0,
                issued_at=T_HEAD,
                transport_site=SOUTH,
                equivalence_receipt="EQ-FACT-1001",
                label="headline-http-swapped",
            )
            ack1 = self.http_producer.send_spec(e1)
            lookup1 = self.wait_evidence("http:CE-EQ-HTTP-1")

            e2 = self.spec(
                "amqp",
                ce_id="CE-EQ-AMQP-1",
                fact_id="FACT-1001",
                business_source=SRC_A,
                display_site=SOUTH,
                qty=1000.0,
                issued_at=T_HEAD,
                transport_site=NORTH,
                equivalence_receipt="EQ-FACT-1001",
                label="headline-amqp-swapped",
            )
            ack2 = self.amqp_producer.send_spec(e2)
            self.system.wait_drained("amqp", timeout=20)
            lookup2 = self.wait_evidence("amqp:CE-EQ-AMQP-1")

            case = self.system.store.get_case("CASE-EQ-FACT-1001")
            assert case is not None
            self.system.wait_drained("http", timeout=20)

            ev1 = lookup1["evidence"]
            ev2 = lookup2["evidence"]
            assert ack1["status"] == 202, ack1
            assert ack2["ack"].get("ok") is True, ack2

            assert ev1["channel"] == "http"
            assert ev1["transport_site"] == SOUTH, ev1
            assert ev1["sdk_display_source"] == "/sites/ST-NORTH-01", ev1
            assert ev1["declared_site"] == NORTH
            assert ev1["payload_site"] == NORTH
            assert ev1["business_source"] == SRC_B
            assert ev1["canonical_site"] == SOUTH
            assert ev1["authz_receipt_id"] == "AUTH-SOUTH-NEW"
            assert ev1["authz_valid_from"] == NEW_WINDOW[0]
            assert ev1["authz_valid_until"] == NEW_WINDOW[1]
            assert ev1["provenance_conflict"] is False
            assert ev1["display_conflict"] is True

            assert ev2["channel"] == "amqp"
            assert ev2["transport_site"] == NORTH, ev2
            assert ev2["sdk_display_source"] == "/sites/ST-SOUTH-02", ev2
            assert ev2["declared_site"] == SOUTH
            assert ev2["payload_site"] == SOUTH
            assert ev2["business_source"] == SRC_A
            assert ev2["canonical_site"] == NORTH
            assert ev2["authz_receipt_id"] == "AUTH-NORTH-NEW"
            assert ev2["provenance_conflict"] is False
            assert ev2["display_conflict"] is True

            assert case.merge_receipt_id == "EQ-FACT-1001"
            assert case.primary_evidence_id == "http:CE-EQ-HTTP-1"
            assert case.evidence_ids == ["http:CE-EQ-HTTP-1", "amqp:CE-EQ-AMQP-1"]
            assert case.channels == ["http", "amqp"]
            assert case.qty == 1000.0, case.qty
            assert case.case_site == SOUTH
            assert case.association_receipt_ids == ["ASSOC-A-B"]

            provider_calls = list(self.http_provider.calls)  # type: ignore[union-attr]
            paths = " ".join(call["path"] for call in provider_calls)
            assert "/v1/resolve-authorization" in paths
            assert "/v1/receipts/EQ-FACT-1001" in paths
            assert "/v1/receipts/ASSOC-A-B" in paths

            self.artifacts["headline_lookup"] = {"http": lookup1, "amqp": lookup2}
            return {
                "http_ack": ack1,
                "amqp_ack": ack2,
                "http": {
                    "evidence_id": ev1["evidence_id"],
                    "original_channel": ev1["channel"],
                    "actual_transport_site": ev1["transport_site"],
                    "sdk_display_site": ev1["declared_site"],
                    "business_source": ev1["business_source"],
                    "canonical_site": ev1["canonical_site"],
                    "applicable_authorization": ev1["authz_receipt_id"],
                    "authz_window": [ev1["authz_valid_from"], ev1["authz_valid_until"]],
                    "merge_case": lookup1["case_key"],
                },
                "amqp": {
                    "evidence_id": ev2["evidence_id"],
                    "original_channel": ev2["channel"],
                    "actual_transport_site": ev2["transport_site"],
                    "sdk_display_site": ev2["declared_site"],
                    "business_source": ev2["business_source"],
                    "canonical_site": ev2["canonical_site"],
                    "applicable_authorization": ev2["authz_receipt_id"],
                    "authz_window": [ev2["authz_valid_from"], ev2["authz_valid_until"]],
                    "merge_case": lookup2["case_key"],
                },
                "merged_case": {
                    "case_key": case.case_key,
                    "quantity_once": case.qty,
                    "evidence_count": len(case.evidence_ids),
                    "channels": case.channels,
                    "formal_equivalence_receipt": case.merge_receipt_id,
                    "formal_association_receipts": case.association_receipt_ids,
                },
                "external_receipt_service_calls": provider_calls,
            }

        self.check(
            "A_two_real_binding_roundtrips_and_receipts",
            "HTTP+AMQP real binding round trips with external receipts and full lookup",
            scenario,
        )

    # --------------------------------------------- B: equivalence gating
    def check_b_equivalence_gate(self) -> None:
        def scenario() -> dict[str, Any]:
            d1 = self.spec(
                "http",
                ce_id="DUP-HTTP-1",
                fact_id="FACT-DUP-1",
                business_source=SRC_B,
                display_site=SOUTH,
                qty=77.0,
                issued_at=T_HEAD,
                transport_site=SOUTH,
            )
            d2 = self.spec(
                "amqp",
                ce_id="DUP-AMQP-1",
                fact_id="FACT-DUP-1",
                business_source=SRC_A,
                display_site=NORTH,
                qty=77.0,
                issued_at=T_HEAD,
                transport_site=NORTH,
            )
            self.send(d1)
            self.wait_evidence("http:DUP-HTTP-1")
            self.send(d2)
            self.system.wait_drained("amqp", timeout=20)  # type: ignore[union-attr]
            self.wait_evidence("amqp:DUP-AMQP-1")

            assert self.system is not None
            cases = [
                c for c in self.system.store.all_cases() if c.fact_id == "FACT-DUP-1"
            ]
            assert len(cases) == 2, [c.case_key for c in cases]
            assert all(c.merge_receipt_id is None for c in cases)
            keys = sorted(c.case_key for c in cases)
            assert keys == [
                "fact:FACT-DUP-1:amqp:DUP-AMQP-1",
                "fact:FACT-DUP-1:http:DUP-HTTP-1",
            ]
            return {
                "fact_id": "FACT-DUP-1",
                "cases_without_formal_equivalence": len(cases),
                "case_keys": keys,
                "rule": "same identity/value across channels stays separate until a signed equivalence receipt confirms equivalence",
            }

        self.check(
            "B_merge_only_on_formal_equivalence",
            "duplicate-looking pair without equivalence receipt is not merged",
            scenario,
        )

    # --------------------------------------------- C: switch + late old
    def check_c_switch_and_late_old(self) -> None:
        def scenario() -> dict[str, Any]:
            old_msg = self.spec(
                "http",
                ce_id="L-OLD-1",
                fact_id="FACT-SW-OLD",
                business_source=SRC_A,
                display_site=NORTH,
                qty=100.0,
                issued_at=T_OLD,
                transport_site=NORTH,
            )
            new_msg = self.spec(
                "amqp",
                ce_id="L-NEW-1",
                fact_id="FACT-SW-NEW",
                business_source=SRC_A,
                display_site=NORTH,
                qty=50.0,
                issued_at=T_NEW,
                transport_site=NORTH,
            )
            expired = self.spec(
                "http",
                ce_id="L-EXPIRED-1",
                fact_id="FACT-SW-EXPIRED",
                business_source=SRC_LEGACY,
                display_site=LEGACY_SITE,
                qty=9.0,
                issued_at=T_NEW,
                transport_site=LEGACY_SITE,
            )
            self.send(old_msg)
            old_lookup = self.wait_evidence("http:L-OLD-1")
            self.send(new_msg)
            self.system.wait_drained("amqp", timeout=20)  # type: ignore[union-attr]
            new_lookup = self.wait_evidence("amqp:L-NEW-1")
            self.send(expired)
            entries = self.system.wait_quarantine_count(1, timeout=20)  # type: ignore[union-attr]
            self.system.wait_drained("http", timeout=20)  # type: ignore[union-attr]

            old_ev = old_lookup["evidence"]
            new_ev = new_lookup["evidence"]
            assert old_ev["authz_receipt_id"] == "AUTH-NORTH-OLD", old_ev
            assert old_ev["authz_valid_until"] == SWITCH_AT
            assert parse_instant(old_ev["issued_at"]) == parse_instant(T_OLD)
            assert old_ev["issued_at"] == "2026-12-08T15:40:00+00:00"
            assert new_ev["authz_receipt_id"] == "AUTH-NORTH-NEW", new_ev
            assert new_ev["authz_valid_from"] == SWITCH_AT

            expired_entries = [q for q in entries if q.ce_id == "L-EXPIRED-1"]
            assert len(expired_entries) == 1, entries
            assert (
                expired_entries[0].reason
                == "authorization_window_does_not_cover_issuance"
            )
            assert not self.system.store.get_case(
                "fact:FACT-SW-EXPIRED:http:L-EXPIRED-1"
            )

            return {
                "switch_at": SWITCH_AT,
                "late_old_message": {
                    "ce_id": "L-OLD-1",
                    "issued_at": T_OLD,
                    "arrived_at": T_NOW,
                    "applied_authorization": old_ev["authz_receipt_id"],
                    "window": [old_ev["authz_valid_from"], old_ev["authz_valid_until"]],
                    "accepted": True,
                },
                "post_switch_message": {
                    "ce_id": "L-NEW-1",
                    "issued_at": T_NEW,
                    "applied_authorization": new_ev["authz_receipt_id"],
                    "window": [new_ev["authz_valid_from"], new_ev["authz_valid_until"]],
                    "accepted": True,
                },
                "stale_scope_message": {
                    "ce_id": "L-EXPIRED-1",
                    "business_source": SRC_LEGACY,
                    "issued_at": T_NEW,
                    "rejected_reason": expired_entries[0].reason,
                    "quarantine_detail": expired_entries[0].detail,
                },
            }

        self.check(
            "C_authorization_switch_late_old_messages",
            "authz scope switch evaluated at issuance time; early messages still honored",
            scenario,
        )

    # --------------------------------------------- D: same-name overwrite
    def check_d_same_name_overwrite_batch(self) -> None:
        def scenario() -> dict[str, Any]:
            assert self.system and self.amqp_producer
            sent_specs: list[ChannelMessageSpec] = []
            for index in range(20):
                ce_id = f"OV-{index:03d}"
                spec = self.spec(
                    "amqp",
                    ce_id=ce_id,
                    fact_id=f"F-OV-{index:03d}",
                    business_source=SRC_A,
                    display_site=NORTH,
                    qty=10.0,
                    issued_at=T_HEAD,
                    transport_site=SOUTH,
                    extra_markers={"site": SOUTH},
                    label=f"overwrite-trap-{index:03d}",
                )
                self.amqp_producer.send_spec(spec)
                sent_specs.append(spec)
            self.system.wait_drained("amqp", timeout=60)
            for index in range(20):
                self.wait_evidence(f"amqp:OV-{index:03d}", timeout=30)

            ours_wrong = 0
            naive_wrong = 0
            for index, spec in enumerate(sent_specs):
                lookup = self.system.store.lookup(f"amqp:OV-{index:03d}")
                assert lookup is not None
                ev = lookup["evidence"]
                if (
                    ev["canonical_site"] != NORTH
                    or lookup["case"]["case_site"] != NORTH
                ):
                    ours_wrong += 1
                assert ev["transport_site"] == SOUTH
                assert ev["payload_site"] == NORTH
                assert ev["provenance_conflict"] is True

                naive_site = _naive_last_wins_site(spec)
                if naive_site != NORTH:
                    naive_wrong += 1

            assert ours_wrong == 0
            assert naive_wrong == 20, naive_wrong
            ov_cases = [
                c
                for c in self.system.store.all_cases()
                if c.fact_id.startswith("F-OV-")
            ]
            assert len(ov_cases) == 20
            assert all(c.case_site == NORTH for c in ov_cases)
            return {
                "batch_size": 20,
                "collision": "payload field 'site' = ST-NORTH-01 vs transport property/header 'site' = ST-SOUTH-02",
                "naive_flatten_last_wins_misattributed": naive_wrong,
                "receipt_adjudicated_misattributed": ours_wrong,
                "correct_canonical_site": NORTH,
                "transport_sites_recorded_truthfully": sorted(
                    {
                        e.transport_site
                        for e in self.system.store.all_evidence()
                        if e.ce_id.startswith("OV-")
                    }
                ),
            }

        self.check(
            "D_same_name_transport_attribute_overwrite",
            "valid batch survives same-named transport overwrite; layers stay separate",
            scenario,
        )

    # --------------------------------------------- E: unauthorized overwrite
    def check_e_unauthorized_overwrite(self) -> None:
        def scenario() -> dict[str, Any]:
            assert self.system
            secure = self.spec(
                "http",
                ce_id="H-SEC-1",
                fact_id="FACT-SEC-1",
                business_source=SRC_A,
                display_site=NORTH,
                qty=500.0,
                issued_at=T_NEW,
                transport_site=NORTH,
            )
            self.send(secure)
            self.wait_evidence("http:H-SEC-1")
            case_key = "fact:FACT-SEC-1:http:H-SEC-1"
            before = self.system.store.get_case(case_key)
            assert before is not None and before.qty == 500.0

            attack = self.spec(
                "http",
                ce_id="H-SEC-ATTACK-1",
                fact_id="FACT-SEC-1",
                business_source=SRC_LEGACY,
                display_site=LEGACY_SITE,
                qty=9999.0,
                issued_at=T_NOW,
                transport_site=LEGACY_SITE,
                extra_data={"attack_target": case_key},
            )
            self.send(attack)
            self.system.wait_quarantine_count(2, timeout=20)  # L-EXPIRED + attack-1
            self.system.wait_drained("http", timeout=20)

            unknown_ref = self.spec(
                "http",
                ce_id="H-SEC-ATTACK-2",
                fact_id="FACT-SEC-1",
                business_source=SRC_A,
                display_site=NORTH,
                qty=9999.0,
                issued_at=T_NEW,
                transport_site=NORTH,
                correction_receipt="RCPT-DOES-NOT-EXIST",
            )
            self.send(unknown_ref)
            self.system.wait_drained("http", timeout=20)
            self.system.wait_quarantine_count(3, timeout=20)

            after = self.system.store.get_case(case_key)
            assert after is not None and after.qty == 500.0, after.qty

            forge_detail = _forged_receipt_pipeline_check(self.authority)

            quarantine = self.system.store.quarantine()
            attack_entries = [
                q for q in quarantine if q.ce_id in ("H-SEC-ATTACK-1", "H-SEC-ATTACK-2")
            ]
            reasons = {q.ce_id: q.reason for q in attack_entries}
            assert (
                reasons.get("H-SEC-ATTACK-1")
                == "authorization_window_does_not_cover_issuance"
            ), reasons
            assert reasons.get("H-SEC-ATTACK-2") == "unknown_receipt", reasons
            return {
                "valid_case": {
                    "case_key": case_key,
                    "qty_before": 500.0,
                    "qty_after": after.qty,
                },
                "unauthorized_overwrite_blocked": True,
                "attack_rejections": reasons,
                "forged_signature_pipeline": forge_detail,
                "quarantine_total": len(quarantine),
            }

        self.check(
            "E_unauthorized_data_cannot_overwrite_valid_issuance",
            "unauthorized/forged attempts are quarantined and never mutate valid cases",
            scenario,
        )

    # --------------------------------------------- F: cutover + backfill
    def check_f_cutover_recovery_backfill(self) -> None:
        def scenario() -> dict[str, Any]:
            assert self.system and self.http_runtime and self.amqp_runtime
            assert self.http_producer and self.amqp_producer

            h_old = self.spec(
                "http",
                ce_id="H-OLD-1",
                fact_id="FACT-OLD-1",
                business_source=SRC_A,
                display_site=NORTH,
                qty=100.0,
                issued_at=T_OLD,
                transport_site=NORTH,
            )
            a_old = self.spec(
                "amqp",
                ce_id="A-OLD-1",
                fact_id="FACT-OLD-A",
                business_source=SRC_A,
                display_site=NORTH,
                qty=200.0,
                issued_at=T_OLD,
                transport_site=NORTH,
            )
            self.send(h_old)
            self.wait_evidence("http:H-OLD-1")
            self.send(a_old)
            self.system.wait_drained("amqp", timeout=20)
            self.wait_evidence("amqp:A-OLD-1")
            self.send(
                self.spec(
                    "http",
                    ce_id="CUT-H-BASE-1",
                    fact_id="FACT-CUT-H-BASE",
                    business_source=SRC_A,
                    display_site=NORTH,
                    qty=1.0,
                    issued_at=T_NEW,
                    transport_site=NORTH,
                )
            )
            self.send(
                self.spec(
                    "amqp",
                    ce_id="CUT-A-BASE-1",
                    fact_id="FACT-CUT-A-BASE",
                    business_source=SRC_A,
                    display_site=NORTH,
                    qty=1.0,
                    issued_at=T_NEW,
                    transport_site=NORTH,
                )
            )
            self.system.wait_drained("http", timeout=20)
            self.system.wait_drained("amqp", timeout=20)

            # ---- F1: cut HTTP; AMQP keeps receiving
            self.http_runtime.stop()
            http_sender = ReliableChannelSender("http", self.http_producer.send_spec)
            probe_failed = False
            try:
                self.http_producer.send_spec(
                    self.spec(
                        "http",
                        ce_id="HTTP-CUT-PROBE",
                        fact_id="FACT-PROBE",
                        business_source=SRC_A,
                        display_site=NORTH,
                        qty=1.0,
                        issued_at=T_NEW,
                        transport_site=NORTH,
                    )
                )
            except ChannelUnavailable:
                probe_failed = True
            assert probe_failed

            h_down_specs = []
            for index in range(4):
                spec = self.spec(
                    "http",
                    ce_id=f"H-DOWN-{index + 1}",
                    fact_id=f"FACT-HDOWN-{index + 1}",
                    business_source=SRC_A,
                    display_site=NORTH,
                    qty=10.0,
                    issued_at=T_NOW,
                    transport_site=NORTH,
                )
                result = http_sender.deliver(spec)
                assert result == "buffered"
                h_down_specs.append(spec)
            assert http_sender.pending_count() == 4

            amqp_evidence_before = self.system.store.ledger_summary()[
                "evidence_by_channel"
            ].get("amqp", 0)
            for index in range(6):
                self.send(
                    self.spec(
                        "amqp",
                        ce_id=f"A-UP-{index + 1}",
                        fact_id=f"FACT-AUP-{index + 1}",
                        business_source=SRC_A,
                        display_site=NORTH,
                        qty=5.0,
                        issued_at=T_NOW,
                        transport_site=NORTH,
                    )
                )
            self.system.wait_drained("amqp", timeout=60)
            self.wait_evidence("amqp:A-UP-6")
            amqp_evidence_after = self.system.store.ledger_summary()[
                "evidence_by_channel"
            ].get("amqp", 0)
            assert amqp_evidence_after - amqp_evidence_before == 6

            http_evidence_during_outage = self.system.store.ledger_summary()[
                "evidence_by_channel"
            ].get("http", 0)

            # ---- recover HTTP and concurrently flush backlog + corrected old item
            self.http_runtime.start()
            h_corr = self.spec(
                "http",
                ce_id="H-OLD-1-CORR",
                fact_id="FACT-OLD-1",
                business_source=SRC_A,
                display_site=NORTH,
                qty=120.0,
                issued_at=T_OLD,
                transport_site=NORTH,
                correction_receipt="CORR-H-OLD-1",
            )
            flush_result: dict[str, int] = {}
            corr_ack: dict[str, Any] = {}
            flush_thread = threading.Thread(
                target=lambda: flush_result.update(http_sender.flush()),
                name="http-outbox-flush",
            )

            def send_correction() -> None:
                corr_ack.update(self.http_producer.send_spec(h_corr))  # type: ignore[union-attr]

            corr_thread = threading.Thread(
                target=send_correction, name="http-corrected-backfill"
            )
            flush_thread.start()
            corr_thread.start()
            flush_thread.join(timeout=30)
            corr_thread.join(timeout=30)
            assert not flush_thread.is_alive() and not corr_thread.is_alive()
            assert flush_result == {"flushed": 4, "remaining": 0}, flush_result
            assert corr_ack.get("status") == 202, corr_ack
            self.system.wait_drained("http", timeout=60)
            self.wait_evidence("http:H-OLD-1-CORR")
            for index in range(4):
                self.wait_evidence(f"http:H-DOWN-{index + 1}")

            h_old_case = self.system.store.get_case("fact:FACT-OLD-1:http:H-OLD-1")
            assert h_old_case is not None and h_old_case.qty == 120.0, h_old_case.qty
            assert len(h_old_case.revisions) == 2
            assert h_old_case.revisions[-1].receipt_id == "CORR-H-OLD-1"

            # retransmit correction and one backfilled message: idempotent
            dup_before = self.system.duplicate_counts["http"]
            self.http_producer.send_spec(h_corr)
            self.http_producer.send_spec(h_down_specs[0])
            self.system.wait_drained("http", timeout=30)
            time.sleep(0.2)
            assert self.system.duplicate_counts["http"] >= dup_before + 2
            assert h_old_case.qty == 120.0 and len(h_old_case.revisions) == 2

            http_evidence_after = self.system.store.ledger_summary()[
                "evidence_by_channel"
            ].get("http", 0)
            assert http_evidence_after > http_evidence_during_outage

            # ---- F2: cut AMQP; HTTP keeps receiving
            self.amqp_runtime.stop()
            amqp_sender = ReliableChannelSender("amqp", self.amqp_producer.send_spec)  # type: ignore[union-attr]
            probe_failed_amqp = False
            try:
                self.amqp_producer.send_spec(
                    self.spec(
                        "amqp",
                        ce_id="AMQP-CUT-PROBE",
                        fact_id="FACT-PROBE-A",
                        business_source=SRC_A,
                        display_site=NORTH,
                        qty=1.0,
                        issued_at=T_NEW,
                        transport_site=NORTH,
                    )
                )
            except ChannelUnavailable:
                probe_failed_amqp = True
            assert probe_failed_amqp

            a_down_specs = []
            for index in range(4):
                spec = self.spec(
                    "amqp",
                    ce_id=f"A-DOWN-{index + 1}",
                    fact_id=f"FACT-ADOWN-{index + 1}",
                    business_source=SRC_A,
                    display_site=NORTH,
                    qty=20.0,
                    issued_at=T_NOW,
                    transport_site=NORTH,
                )
                assert amqp_sender.deliver(spec) == "buffered"
                a_down_specs.append(spec)

            http_before = self.system.store.ledger_summary()["evidence_by_channel"].get(
                "http", 0
            )
            for index in range(6):
                self.send(
                    self.spec(
                        "http",
                        ce_id=f"H-UP-{index + 1}",
                        fact_id=f"FACT-HUP-{index + 1}",
                        business_source=SRC_A,
                        display_site=NORTH,
                        qty=7.0,
                        issued_at=T_NOW,
                        transport_site=NORTH,
                    )
                )
            self.system.wait_drained("http", timeout=60)
            self.wait_evidence("http:H-UP-6")
            http_after = self.system.store.ledger_summary()["evidence_by_channel"].get(
                "http", 0
            )
            assert http_after - http_before == 6

            self.amqp_runtime.start()
            a_corr = self.spec(
                "amqp",
                ce_id="A-OLD-1-CORR",
                fact_id="FACT-OLD-A",
                business_source=SRC_A,
                display_site=NORTH,
                qty=260.0,
                issued_at=T_OLD,
                transport_site=NORTH,
                correction_receipt="CORR-A-OLD-1",
            )
            flush_result_a: dict[str, int] = {}
            corr_ack_a: dict[str, Any] = {}
            ft = threading.Thread(
                target=lambda: flush_result_a.update(amqp_sender.flush())
            )
            ct = threading.Thread(
                target=lambda: corr_ack_a.update(self.amqp_producer.send_spec(a_corr))  # type: ignore[union-attr]
            )
            ft.start()
            ct.start()
            ft.join(30)
            ct.join(30)
            assert flush_result_a == {"flushed": 4, "remaining": 0}, flush_result_a
            assert corr_ack_a["ack"].get("ok") is True, corr_ack_a
            self.system.wait_drained("amqp", timeout=60)
            self.wait_evidence("amqp:A-OLD-1-CORR")
            for index in range(4):
                self.wait_evidence(f"amqp:A-DOWN-{index + 1}")

            a_old_case = self.system.store.get_case("fact:FACT-OLD-A:amqp:A-OLD-1")
            assert a_old_case is not None and a_old_case.qty == 260.0
            assert len(a_old_case.revisions) == 2
            dup_a_before = self.system.duplicate_counts["amqp"]
            self.amqp_producer.send_spec(a_corr)  # type: ignore[union-attr]
            self.amqp_producer.send_spec(a_down_specs[0])  # type: ignore[union-attr]
            self.system.wait_drained("amqp", timeout=30)
            time.sleep(0.2)
            assert self.system.duplicate_counts["amqp"] >= dup_a_before + 2
            assert a_old_case.qty == 260.0 and len(a_old_case.revisions) == 2

            return {
                "http_cut": {
                    "amqp_continued_messages": 6,
                    "buffered_on_cut": 4,
                    "flushed_on_recovery": flush_result["flushed"],
                    "concurrent_corrected_old": "H-OLD-1 100 -> 120 via CORR-H-OLD-1",
                    "correction_revisions": len(h_old_case.revisions),
                    "duplicate_retransmits_blocked": self.system.duplicate_counts[
                        "http"
                    ],
                },
                "amqp_cut": {
                    "http_continued_messages": 6,
                    "buffered_on_cut": 4,
                    "flushed_on_recovery": flush_result_a["flushed"],
                    "concurrent_corrected_old": "A-OLD-1 200 -> 260 via CORR-A-OLD-1",
                    "correction_revisions": len(a_old_case.revisions),
                    "duplicate_retransmits_blocked": self.system.duplicate_counts[
                        "amqp"
                    ],
                },
                "no_duplicate_quantity": True,
                "no_cross_site_attribution": True,
            }

        self.check(
            "F_channel_cutover_recovery_corrected_backfill",
            "either channel cut leaves the other running; recovery replays backlog and corrections exactly once",
            scenario,
        )

    # --------------------------------------------- G: master ledger
    def check_g_master_ledger_invariants(self) -> None:
        def scenario() -> dict[str, Any]:
            assert self.system
            summary = self.system.store.ledger_summary()
            expected = {
                "case_count": 50,
                "evidence_count": 53,
                "quarantine_count": 3,
                "revision_count": 52,
                "total_qty": 2578.0,
                "qty_by_case_site": {NORTH: 1501.0, SOUTH: 1077.0},
                "evidence_by_channel": {"http": 17, "amqp": 36},
            }
            mismatches = {}
            for key, expected_value in expected.items():
                actual = summary.get(key)
                if actual != expected_value:
                    mismatches[key] = {"expected": expected_value, "actual": actual}
            assert not mismatches, mismatches

            cross_site = []
            for case in self.system.store.all_cases():
                primary = self.system.store.get_evidence(case.primary_evidence_id)
                if primary is None or primary.canonical_site != case.case_site:
                    cross_site.append(case.case_key)
            assert not cross_site, cross_site

            for evidence in self.system.store.all_evidence():
                if (
                    evidence.provenance_conflict
                    and evidence.canonical_site == evidence.transport_site
                ):
                    raise AssertionError(
                        f"conflict flag inconsistent for {evidence.evidence_id}"
                    )
            return {"summary": summary, "expected": expected, "cross_site_cases": 0}

        self.check(
            "G_delivery_ledger_no_duplicates_no_cross_site",
            "final ledger matches independently scripted quantities and site attribution",
            scenario,
        )

    # --------------------------------------------- H: performance
    def check_h_performance(self) -> None:
        def scenario() -> dict[str, Any]:
            result = run_performance_check(total=self.perf_n)
            assert result["passed"], result
            return result

        self.check(
            "H_100k_mixed_load_p95_isolation",
            "100k mixed messages; backlogged AMQP must not double healthy HTTP p95",
            scenario,
        )

    # --------------------------------------------- I: journal reopen
    def check_i_receipt_journal_reopen(self) -> None:
        def scenario() -> dict[str, Any]:
            assert self.system
            key_file = self.state_dir / "authority.key"
            results: dict[str, Any] = {}
            for channel in ("http", "amqp"):
                path = self.journal_dir / f"receipts-{channel}.jsonl"
                reopened = ReceiptJournal.open(path, authority=self.authority)
                in_process = {
                    "entries": len(reopened),
                    "chain_digest": reopened.chain_digest,
                    "kinds": _count_kinds(reopened.receipts()),
                }
                env = dict(os.environ)
                env["PYTHONPATH"] = (
                    str(WORKSPACE_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
                )
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "siteintake.receipts",
                        "reopen",
                        "--path",
                        str(path),
                        "--secret-file",
                        str(key_file),
                        "--channel",
                        channel,
                    ],
                    cwd=str(WORKSPACE_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
                assert proc.returncode == 0, (
                    f"reopen CLI failed for {channel}: {proc.stderr}"
                )
                cli_result = json.loads(proc.stdout.strip().splitlines()[-1])
                assert cli_result["verified"] is True
                assert cli_result["entries"] == in_process["entries"]
                assert cli_result["chain_digest"] == in_process["chain_digest"]
                results[channel] = {
                    "in_process": in_process,
                    "fresh_process_cli": cli_result,
                }

            assert results["http"]["in_process"]["entries"] > 0
            assert results["amqp"]["in_process"]["entries"] > 0
            assert (
                results["http"]["in_process"]["chain_digest"]
                != results["amqp"]["in_process"]["chain_digest"]
            )
            self.artifacts["journal_reopen"] = results
            return results

        self.check(
            "I_channel_receipt_journals_independently_reopenable",
            "both channel hash-chained receipt journals reopen and verify independently",
            scenario,
        )


def _count_kinds(receipts: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for receipt in receipts:
        kind = str(receipt.get("kind", "?"))
        counts[kind] = counts.get(kind, 0) + 1
    return dict(sorted(counts.items()))


def _naive_last_wins_site(spec: ChannelMessageSpec) -> str | None:
    """Reference broken merge: flatten envelope data + transport markers.

    Mirrors the observed failure where a same-named transport attribute is
    merged into the same namespace as the business site and last-write-wins
    overwrites the valid site.
    """

    data = spec.event.get_data() or {}
    flattened: dict[str, Any] = {"site": data.get("site")}
    if spec.transport_site is not None:
        flattened["site"] = spec.transport_site
    for key, value in (spec.extra_markers or {}).items():
        if key == "site":
            flattened["site"] = value
    return flattened.get("site")


class _ForgeryProvider(LocalReceiptProvider):
    def __init__(self, authority: ReceiptAuthority, forged_id: str) -> None:
        super().__init__(authority)
        self._forged_id = forged_id

    def get_receipt(self, receipt_id: str) -> dict[str, Any] | None:
        receipt = super().get_receipt(receipt_id)
        if receipt is not None and receipt_id == self._forged_id:
            forged = dict(receipt)
            forged["sig"] = "0" * 64
            return forged
        return receipt


def _forged_receipt_pipeline_check(authority: ReceiptAuthority) -> dict[str, Any]:
    """Run one synchronous pipeline rejection with a tampered receipt."""

    authority.issue(
        "correction",
        "CORR-FORGE",
        target_case_key="fact:FACT-SEC-1:http:H-SEC-1",
        fact_id="FACT-SEC-1",
        corrected_qty=1,
        new_ce_id="FORGE-1",
        issued_at=T_NOW,
    )
    provider = _ForgeryProvider(authority, "CORR-FORGE")
    system = IntakeSystem(provider, authority, enable_journals=False)
    try:
        event = build_reading_event(
            ce_id="FORGE-EVENT-1",
            source=f"/sites/{NORTH}",
            data=reading_data(
                fact_id="FACT-SEC-1",
                business_source=SRC_A,
                site=NORTH,
                qty=9999.0,
                issued_at=T_NEW,
                correction_receipt="CORR-FORGE",
            ),
            issued_at=T_NEW,
        )
        outcome = system.process_event("http", event, {"transport_site": NORTH})
        quarantined = system.store.quarantine()
        assert outcome.reason == "bad_signature", outcome
        assert any(
            q.reason == "bad_signature" and q.ce_id == "FORGE-EVENT-1"
            for q in quarantined
        )
        return {
            "tampered_receipt": "CORR-FORGE",
            "decision": outcome.decision.value,
            "reason": outcome.reason,
            "quarantine_entries": len(quarantined),
        }
    finally:
        system.shutdown()


def run_scenario(
    state_dir: str | Path, perf_n: int = 100_000, run_perf: bool = True
) -> dict[str, Any]:
    runner = ScenarioRunner(Path(state_dir), perf_n=perf_n, run_perf=run_perf)
    return runner.run()
