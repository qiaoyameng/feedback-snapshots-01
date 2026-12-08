"""End-to-end differential verification of safe-equivalent coalescing.

The harness builds real Alembic script packages for the canonical generator
scenarios, runs them through actual Alembic operations (in-process and fresh
subprocesses), reads SQLite state back, probes transition states with
independent connections, and compares at least two migration histories:

* ``legacy``   -- the generator's original consecutive double-copy history;
* ``coalesced``-- the safety-gated output (one copy where inert, split where
                  observables differ);
* ``naive``    -- the blindly shortened single-block control (negative control
                  proving the harness detects the skipped failing write).

It also covers failure rollback, restart/retry reopening, hard-crash recovery
and the million-row disk-write economy ratio.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import traceback
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import alembic
import sqlalchemy

from . import contracts as contracts_mod
from .benchmark import run_write_benchmark
from .coalesce import decide_boundary
from .coalesce import plan_groups
from .contracts import Scenario
from .observe import Snapshot
from .observe import capture_snapshot
from .observe import check_expectations
from .observe import compare_snapshots
from .observe import run_probe
from .contracts import ProbeSpec
from .recovery import recover_stale_temp
from .recovery import stale_temp_tables
from .render import HistoryLayout
from .render import render_history
from .runner import StageResult
from .runner import alembic_subprocess
from .runner import alembic_version
from .runner import downgrade_inproc
from .runner import list_tables
from .runner import seed_database
from .runner import upgrade_inproc

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WORKDIR = REPO_ROOT / ".coalesce_run"
DEFAULT_REPORT = REPO_ROOT / "coalesce_reports" / "verification-report.json"


@dataclass
class Check:
    id: str
    ok: bool
    detail: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "ok": bool(self.ok), "detail": self.detail}


@dataclass
class CaseResult:
    case: str
    title: str
    status: str = "pending"  # set by finalize(): passed | failed | error
    checks: list[Check] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    detail: dict[str, Any] = field(default_factory=dict)

    def add(self, check_id: str, ok: bool, detail: Any = None) -> bool:
        self.checks.append(Check(id=check_id, ok=bool(ok), detail=detail))
        return bool(ok)

    def finalize(self) -> "CaseResult":
        if self.status != "error":
            self.status = "passed" if all(c.ok for c in self.checks) else "failed"
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "case": self.case,
            "title": self.title,
            "status": self.status,
            "checks": [c.to_dict() for c in self.checks],
            "metrics": self.metrics,
            "detail": self.detail,
        }


@dataclass
class VerificationReport:
    overall: str
    generated_at: str
    environment: dict[str, Any]
    cases: list[CaseResult]

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": "migration_coalescer.verify",
            "overall": self.overall,
            "generated_at": self.generated_at,
            "environment": self.environment,
            "cases": [c.to_dict() for c in self.cases],
            "probe_cases": [
                {
                    "case": c.case,
                    "status": c.status,
                    "detail": {
                        "checks_failed": [
                            {"id": ch.id, "detail": ch.detail}
                            for ch in c.checks
                            if not ch.ok
                        ],
                        "metrics": c.metrics,
                    },
                }
                for c in self.cases
            ],
        }

    def write_json(self, path: Path | str) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self.to_dict(), indent=2, default=str, ensure_ascii=False),
            encoding="utf-8",
        )
        return path


# ---------------------------------------------------------------------------
# Shared run helpers
# ---------------------------------------------------------------------------


def _capture(db_path: Path, scenario: Scenario) -> Snapshot:
    return capture_snapshot(
        db_path,
        scenario.table,
        queries=scenario.queries,
        probes=scenario.probes,
        checksum_sql=scenario.checksum_sql,
    )


def _forward_history(
    layout: HistoryLayout,
    scenario: Scenario,
    rows: int,
    artifacts: Path,
    tag: str,
    *,
    seed: bool = True,
) -> tuple[dict[str, Snapshot], list[StageResult], StageResult]:
    """Upgrade baseline + every rendered group revision, snapshotting each."""

    db_path = layout.db_path
    db_path.parent.mkdir(parents=True, exist_ok=True)
    baseline = upgrade_inproc(
        layout.ini_path,
        layout.baseline_revision,
        artifacts_dir=artifacts,
        name=f"{tag}-baseline",
    )
    if not baseline.ok:
        raise RuntimeError(f"baseline upgrade failed: {baseline.error}")

    if seed:
        seed_database(db_path, scenario.seed, rows)

    snapshots: dict[str, Snapshot] = {"base": _capture(db_path, scenario)}
    runs: list[StageResult] = [baseline]
    for index, revision in enumerate(layout.group_revisions, start=1):
        result = upgrade_inproc(
            layout.ini_path,
            revision,
            artifacts_dir=artifacts,
            name=f"{tag}-fwd-{index:02d}",
        )
        runs.append(result)
        if not result.ok:
            raise RuntimeError(
                f"forward upgrade {revision} failed: {result.error}"
            )
        snapshots[f"g{index}"] = _capture(db_path, scenario)
    return snapshots, runs, baseline


def _copy_total(runs: list[StageResult], *, exclude_baseline: bool = True) -> int:
    selected = runs[1:] if exclude_baseline else runs
    return sum(r.copy_inserts for r in selected)


def _downgrade_chain(
    layout: HistoryLayout,
    scenario: Scenario,
    artifacts: Path,
    tag: str,
) -> tuple[dict[str, Snapshot], list[StageResult]]:
    """Downgrade group revisions in reverse one target at a time."""

    chain = [layout.baseline_revision, *layout.group_revisions]
    snapshots: dict[str, Snapshot] = {}
    runs: list[StageResult] = []
    for target in reversed(chain[:-1]):
        result = downgrade_inproc(
            layout.ini_path,
            target,
            artifacts_dir=artifacts,
            name=f"{tag}-down-{target}",
        )
        runs.append(result)
        if not result.ok:
            raise RuntimeError(
                f"downgrade to {target} failed: {result.error}"
            )
        snapshots[target] = _capture(layout.db_path, scenario)
    return snapshots, runs


def _expectation_checks(
    case: CaseResult,
    check_id_prefix: str,
    snapshot: Snapshot,
    expectations: dict[str, Any],
) -> bool:
    results = check_expectations(snapshot, expectations)
    all_ok = True
    for result in results:
        ok = result["ok"]
        all_ok = all_ok and ok
        case.add(
            f"{check_id_prefix}:{result['probe']}",
            ok,
            {
                "expected": result["expected"],
                "observed": result["observed"],
                "reason": result.get("reason"),
            },
        )
    return all_ok


# ---------------------------------------------------------------------------
# Cases
# ---------------------------------------------------------------------------


def _case_safe_equivalence(workdir: Path, functional_rows: int) -> CaseResult:
    scenario = contracts_mod.build_safe_type_default_pair()
    case = CaseResult(
        case="C1_safe_pair_single_copy_equivalence",
        title="Merge-safe double rebuild collapses to one copy with full parity",
    )
    case_dir = workdir / "cases" / "safe"
    artifacts = case_dir / "artifacts"

    legacy_db = case_dir / "legacy.db"
    legacy_layout = render_history(
        case_dir / "legacy",
        scenario,
        legacy_db,
        tag="safeleg",
    )
    leg_snaps, leg_runs, _ = _forward_history(
        legacy_layout, scenario, functional_rows, artifacts, "safe-leg"
    )
    leg_copies_up = _copy_total(leg_runs)
    case.add(
        "legacy_has_two_real_copies",
        leg_copies_up == 2,
        {"copy_inserts_per_stage": [r.copy_inserts for r in leg_runs[1:]],
         "total": leg_copies_up},
    )

    decision = decide_boundary(
        leg_snaps["g1"], leg_snaps["g2"], boundary="safe:type->default"
    )
    groups = plan_groups(len(scenario.steps), [decision])
    case.add(
        "gate_decides_merge",
        decision.merge is True and groups == [[0, 1]],
        decision.to_dict(),
    )
    case.add(
        "gate_matches_declared_ground_truth",
        decision.merge == scenario.merge_safe,
        {"ground_truth_merge_safe": scenario.merge_safe,
         "gate_merge": decision.merge,
         "rationale": scenario.merge_rationale},
    )
    case.add(
        "intermediate_observationally_inert",
        compare_snapshots(leg_snaps["g1"], leg_snaps["g2"]).equal,
        decision.evidence,
    )

    coalesced_db = case_dir / "coalesced.db"
    coal_layout = render_history(
        case_dir / "coalesced",
        scenario,
        coalesced_db,
        tag="safecoa",
        groups=groups,
    )
    coal_snaps, coal_runs, _ = _forward_history(
        coal_layout, scenario, functional_rows, artifacts, "safe-coa"
    )
    coal_copies_up = _copy_total(coal_runs)
    case.add(
        "coalesced_has_one_real_copy",
        coal_copies_up == 1,
        {"copy_inserts_per_stage": [r.copy_inserts for r in coal_runs[1:]],
         "total": coal_copies_up},
    )

    final_diff = compare_snapshots(leg_snaps["g2"], coal_snaps["g1"])
    case.add(
        "final_state_parity_legacy_vs_coalesced",
        final_diff.equal,
        final_diff.to_dict(),
    )
    base_diff = compare_snapshots(leg_snaps["base"], coal_snaps["base"])
    case.add(
        "baseline_state_parity",
        base_diff.equal,
        base_diff.to_dict(),
    )

    for index, label in enumerate(["base", "g1", "g2"]):
        _expectation_checks(
            case,
            f"legacy_contract_{label}",
            leg_snaps[label],
            scenario.checkpoint_expectations(index),
        )
    _expectation_checks(
        case,
        "coalesced_final_contract",
        coal_snaps["g1"],
        scenario.checkpoint_expectations(2),
    )
    case.add(
        "probe_battery_rolls_back_everywhere",
        all(
            snap.probe_rollback_ok
            for snap in [*leg_snaps.values(), *coal_snaps.values()]
        ),
        {
            label: {
                "before": snap.probe_rows_before,
                "after": snap.probe_rows_after,
            }
            for label, snap in {**leg_snaps, **coal_snaps}.items()
        },
    )

    # Downgrade route parity and copy counts.
    leg_down, leg_down_runs = _downgrade_chain(
        legacy_layout, scenario, artifacts, "safe-leg-down"
    )
    coal_down, coal_down_runs = _downgrade_chain(
        coal_layout, scenario, artifacts, "safe-coa-down"
    )
    leg_down_copies = sum(r.copy_inserts for r in leg_down_runs)
    coal_down_copies = sum(r.copy_inserts for r in coal_down_runs)
    case.add(
        "downgrade_legacy_two_copies",
        leg_down_copies == 2,
        {"per_stage": [r.copy_inserts for r in leg_down_runs],
         "total": leg_down_copies},
    )
    case.add(
        "downgrade_coalesced_one_copy",
        coal_down_copies == 1,
        {"per_stage": [r.copy_inserts for r in coal_down_runs],
         "total": coal_down_copies},
    )
    leg_reverse_base = leg_down["0001"]
    coal_reverse_base = coal_down["0001"]
    case.add(
        "downgrade_returns_to_baseline_legacy",
        compare_snapshots(leg_reverse_base, leg_snaps["base"]).equal,
        compare_snapshots(leg_reverse_base, leg_snaps["base"]).to_dict(),
    )
    case.add(
        "downgrade_parity_legacy_vs_coalesced",
        compare_snapshots(leg_reverse_base, coal_reverse_base).equal,
        compare_snapshots(leg_reverse_base, coal_reverse_base).to_dict(),
    )
    _expectation_checks(
        case,
        "legacy_downgrade_base_contract",
        leg_reverse_base,
        scenario.checkpoint_expectations(0),
    )

    case.metrics = {
        "functional_rows": functional_rows,
        "upgrade_copies_legacy": leg_copies_up,
        "upgrade_copies_coalesced": coal_copies_up,
        "downgrade_copies_legacy": leg_down_copies,
        "downgrade_copies_coalesced": coal_down_copies,
        "legacy_upgrade_seconds": round(sum(r.duration_s for r in leg_runs), 2),
        "coalesced_upgrade_seconds": round(sum(r.duration_s for r in coal_runs), 2),
    }
    case.detail = {
        "decision": decision.to_dict(),
        "legacy_final_queries": leg_snaps["g2"].queries,
        "coalesced_final_queries": coal_snaps["g1"].queries,
    }
    return case.finalize()


def _case_diff_contract_preserved(workdir: Path, functional_rows: int) -> CaseResult:
    scenario = contracts_mod.build_diff_check_domain_pair()
    case = CaseResult(
        case="C2_observable_intermediate_preserved",
        title="Contract-relevant intermediate CHECK failure keeps split",
    )
    case_dir = workdir / "cases" / "diff"
    artifacts = case_dir / "artifacts"

    legacy_db = case_dir / "legacy.db"
    legacy_layout = render_history(
        case_dir / "legacy", scenario, legacy_db, tag="diffleg"
    )
    leg_snaps, leg_runs, _ = _forward_history(
        legacy_layout, scenario, functional_rows, artifacts, "diff-leg"
    )
    leg_copies = _copy_total(leg_runs)
    case.add("legacy_two_real_copies", leg_copies == 2,
             {"per_stage": [r.copy_inserts for r in leg_runs[1:]], "total": leg_copies})

    decision = decide_boundary(
        leg_snaps["g1"], leg_snaps["g2"], boundary="diff:column->check-phase"
    )
    groups = plan_groups(len(scenario.steps), [decision])
    case.add(
        "gate_keeps_split",
        decision.merge is False and groups == [[0], [1]],
        decision.to_dict(),
    )
    case.add(
        "gate_matches_ground_truth",
        decision.merge == scenario.merge_safe,
        {"ground_truth_merge_safe": scenario.merge_safe,
         "gate_merge": decision.merge,
         "changed": decision.changed_dimensions,
         "rationale": scenario.merge_rationale},
    )
    archived_s1 = leg_snaps["g1"].probes.get("archived_write")
    archived_s2 = leg_snaps["g2"].probes.get("archived_write")
    case.add(
        "mid_transition_write_fails_with_old_check",
        archived_s1 is not None
        and archived_s1.outcome == "fail"
        and bool(archived_s1.error_message)
        and "ck_events_status" in (archived_s1.error_message or ""),
        archived_s1.to_dict() if archived_s1 else None,
    )
    case.add(
        "final_transition_same_write_succeeds",
        archived_s2 is not None
        and archived_s2.outcome == "ok"
        and archived_s2.read_value == "archived",
        archived_s2.to_dict() if archived_s2 else None,
    )

    coal_db = case_dir / "coalesced.db"
    coal_layout = render_history(
        case_dir / "coalesced", scenario, coal_db, tag="diffcoa", groups=groups
    )
    coal_snaps, coal_runs, _ = _forward_history(
        coal_layout, scenario, functional_rows, artifacts, "diff-coa"
    )
    coal_copies = _copy_total(coal_runs)
    case.add("coalesced_keeps_two_real_copies", coal_copies == 2,
             {"per_stage": [r.copy_inserts for r in coal_runs[1:]], "total": coal_copies})

    for label_leg, label_coa, idx in [
        ("base", "base", 0),
        ("g1", "g1", 1),
        ("g2", "g2", 2),
    ]:
        parity = compare_snapshots(leg_snaps[label_leg], coal_snaps[label_coa])
        case.add(
            f"checkpoint_parity_{label_leg}_vs_{label_coa}",
            parity.equal,
            parity.to_dict(),
        )
        _expectation_checks(
            case,
            f"legacy_contract_{label_leg}",
            leg_snaps[label_leg],
            scenario.checkpoint_expectations(idx),
        )
        _expectation_checks(
            case,
            f"coalesced_contract_{label_coa}",
            coal_snaps[label_coa],
            scenario.checkpoint_expectations(idx),
        )

    case.add(
        "probe_rollback_isolation",
        all(s.probe_rollback_ok for s in [*leg_snaps.values(), *coal_snaps.values()]),
        {
            label: {"before": s.probe_rows_before, "after": s.probe_rows_after}
            for label, s in {**leg_snaps, **coal_snaps}.items()
        },
    )

    # Negative control: the blindly shortened single-block history.
    naive_db = case_dir / "naive.db"
    naive_layout = render_history(
        case_dir / "naive",
        scenario,
        naive_db,
        tag="diffnaive",
        groups=[[0, 1]],
    )
    naive_snaps, naive_runs, _ = _forward_history(
        naive_layout, scenario, functional_rows, artifacts, "diff-naive"
    )
    naive_copies = _copy_total(naive_runs)
    naive_final = naive_snaps["g1"]
    case.add("naive_control_one_copy", naive_copies == 1,
             {"per_stage": [r.copy_inserts for r in naive_runs[1:]], "total": naive_copies})
    case.add(
        "naive_reaches_same_final_state",
        compare_snapshots(naive_final, leg_snaps["g2"]).equal,
        compare_snapshots(naive_final, leg_snaps["g2"]).to_dict(),
    )
    naive_archived = naive_final.probes.get("archived_write")
    skipped = (
        archived_s1 is not None
        and archived_s1.outcome == "fail"
        and naive_archived is not None
        and naive_archived.outcome == "ok"
    )
    case.add(
        "naive_shortcut_skips_required_mid_failure",
        skipped,
        {
            "legacy_intermediate_archived_probe": (
                archived_s1.to_dict() if archived_s1 else None
            ),
            "naive_merged_endpoint_archived_probe": (
                naive_archived.to_dict() if naive_archived else None
            ),
            "conclusion": (
                "the one-block merge has no S1 checkpoint; the write that "
                "must fail at the original transition is accepted"
            ),
        },
    )
    naive_vs_intermediate = compare_snapshots(naive_final, leg_snaps["g1"])
    case.add(
        "verifier_detects_naive_vs_intermediate_divergence",
        (not naive_vs_intermediate.equal)
        and "write_probes" in naive_vs_intermediate.changed_dimensions
        if hasattr(naive_vs_intermediate, "changed_dimensions")
        else not naive_vs_intermediate.equal,
        naive_vs_intermediate.to_dict(),
    )

    # Downgrade route preserves the reverse transition point too.
    leg_down, leg_down_runs = _downgrade_chain(
        legacy_layout, scenario, artifacts, "diff-leg-down"
    )
    coal_down, coal_down_runs = _downgrade_chain(
        coal_layout, scenario, artifacts, "diff-coa-down"
    )
    case.add(
        "downgrade_legacy_two_copies",
        sum(r.copy_inserts for r in leg_down_runs) == 2,
        {"per_stage": [r.copy_inserts for r in leg_down_runs]},
    )
    case.add(
        "downgrade_coalesced_two_copies",
        sum(r.copy_inserts for r in coal_down_runs) == 2,
        {"per_stage": [r.copy_inserts for r in coal_down_runs]},
    )
    leg_reverse_mid = leg_down["diffleg_001"]
    coal_reverse_mid = coal_down["diffcoa_001"]
    case.add(
        "downgrade_mid_parity_old_check_restored",
        compare_snapshots(leg_reverse_mid, leg_snaps["g1"]).equal
        and compare_snapshots(coal_reverse_mid, coal_snaps["g1"]).equal,
        {
            "legacy": compare_snapshots(leg_reverse_mid, leg_snaps["g1"]).to_dict(),
            "coalesced": compare_snapshots(coal_reverse_mid, coal_snaps["g1"]).to_dict(),
        },
    )
    _expectation_checks(
        case,
        "legacy_downgrade_mid_old_domain",
        leg_reverse_mid,
        scenario.checkpoint_expectations(1),
    )
    leg_reverse_base = leg_down["0001"]
    case.add(
        "downgrade_base_parity",
        compare_snapshots(leg_reverse_base, leg_snaps["base"]).equal,
        compare_snapshots(leg_reverse_base, leg_snaps["base"]).to_dict(),
    )

    case.metrics = {
        "functional_rows": functional_rows,
        "legacy_upgrade_copies": leg_copies,
        "coalesced_upgrade_copies": coal_copies,
        "naive_upgrade_copies": naive_copies,
        "legacy_downgrade_copies": sum(r.copy_inserts for r in leg_down_runs),
        "coalesced_downgrade_copies": sum(r.copy_inserts for r in coal_down_runs),
    }
    case.detail = {
        "gate_decision": decision.to_dict(),
        "legacy_status_queries_s1": leg_snaps["g1"].queries.get("status_domain_rows"),
        "legacy_status_queries_s2": leg_snaps["g2"].queries.get("status_domain_rows"),
        "naive_status_queries": naive_final.queries.get("status_domain_rows"),
    }
    return case.finalize()


def _case_failure_rollback(workdir: Path, functional_rows: int) -> CaseResult:
    scenario = contracts_mod.build_rollback_scenario()
    case = CaseResult(
        case="C3_failing_rebuild_rollback",
        title="A rebuild rejected by the new constraint rolls back cleanly",
    )
    case_dir = workdir / "cases" / "rollback"
    artifacts = case_dir / "artifacts"
    db_path = case_dir / "rollback.db"
    layout = render_history(case_dir / "history", scenario, db_path, tag="rbleg")

    baseline = upgrade_inproc(
        layout.ini_path, "0001", artifacts_dir=artifacts, name="rb-baseline"
    )
    case.add("baseline_upgrade_ok", baseline.ok, baseline.error)
    seed_database(db_path, scenario.seed, functional_rows)

    failing = upgrade_inproc(
        layout.ini_path,
        layout.group_revisions[0],
        artifacts_dir=artifacts,
        name="rb-tighten-fails",
    )
    case.add(
        "tightening_migration_fails",
        (not failing.ok)
        and failing.error is not None
        and "CHECK constraint failed: ck_items_state" in failing.error,
        {"returncode": failing.returncode, "error_tail": (failing.error or "")[-1200:]},
    )

    version = alembic_version(db_path)
    case.add("version_stays_at_baseline", version == "0001", {"alembic_version": version})

    snap = capture_snapshot(
        db_path,
        scenario.table,
        queries=scenario.queries,
        checksum_sql=scenario.checksum_sql,
    )
    old_check = next(
        (c for c in snap.checks if c["name"] == "ck_items_state"), None
    )
    case.add(
        "original_table_and_old_check_intact",
        snap.exists
        and old_check is not None
        and "'a', 'b'" in old_check["expr"].replace('"', "'"),
        {"create_sql": snap.create_sql, "checks": snap.checks, "row_count": snap.row_count},
    )
    case.add(
        "all_rows_preserved",
        snap.row_count == functional_rows
        and snap.checksum is not None
        and snap.checksum[0] == functional_rows
        and snap.checksum[1] == min(50, functional_rows),
        {"row_count": snap.row_count, "checksum": snap.checksum,
         "expected_b_rows": min(50, functional_rows)},
    )
    temps = stale_temp_tables(db_path)
    temp_rows = None
    if temps:
        temp_conn = sqlite3.connect(str(db_path))
        try:
            temp_rows = temp_conn.execute(
                f'SELECT COUNT(*) FROM "{temps[0]}"'
            ).fetchone()[0]
        finally:
            temp_conn.close()
    # The copy transaction is rolled back, so any leftover temp is empty;
    # the original table and its data are the rollback guarantee.
    case.add(
        "failed_copy_rolled_back_no_partial_rows",
        all(t.startswith("_alembic_tmp_") for t in temps)
        and (temp_rows in (None, 0)),
        {"temp_tables": list_tables(db_path), "stale": temps, "temp_rows": temp_rows},
    )
    # Restart-style reconciliation removes the stale temp before retry.
    removed = recover_stale_temp(db_path)
    case.add(
        "restart_recovery_clears_stale_temp_after_failure",
        removed == temps and stale_temp_tables(db_path) == [],
        {"removed": removed, "remaining": stale_temp_tables(db_path)},
    )

    bad_state = run_probe(
        db_path,
        ProbeSpec(
            name="state_c_rejected",
            sql="INSERT INTO items (id, state) VALUES (999999, 'c')",
            expect="fail",
            fail_regex=r"CHECK constraint failed: ck_items_state",
        ),
    )
    good_b = run_probe(
        db_path,
        ProbeSpec(
            name="state_b_allowed_and_rolled_back",
            sql="INSERT INTO items (id, state) VALUES (999998, 'b')",
            read_sql="SELECT state FROM items WHERE id = 999998",
            expect="ok",
        ),
    )
    case.add(
        "independent_connection_still_enforces_old_check",
        bad_state.outcome == "fail"
        and "ck_items_state" in (bad_state.error_message or ""),
        bad_state.to_dict(),
    )
    case.add(
        "valid_write_probe_succeeds_and_rolls_back",
        good_b.outcome == "ok" and good_b.read_value == "b" and good_b.rolled_back,
        good_b.to_dict(),
    )
    case.metrics = {"rows": functional_rows, "alembic_version": version}
    return case.finalize()


def _subprocess_python_module(module: str, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, "-m", module, *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        env=env,
        timeout=300,
        check=False,
    )


def _case_restart_retry(workdir: Path, functional_rows: int) -> CaseResult:
    case = CaseResult(
        case="C4_restart_retry_reopen",
        title="Fresh-process restart/retry verifies data, old queries, reverse structure",
    )
    restart_dir = workdir / "cases" / "restart"
    artifacts = restart_dir / "artifacts"

    # --- 4a: subprocess Alembic stages on the diff scenario ---------------
    diff = contracts_mod.build_diff_check_domain_pair()
    diff_dir = restart_dir / "diff"
    diff_db = diff_dir / "restart-diff.db"
    layout = render_history(diff_dir / "history", diff, diff_db, tag="restartleg")
    base = upgrade_inproc(
        layout.ini_path, "0001", artifacts_dir=artifacts, name="restart-diff-baseline"
    )
    case.add("restart_diff_baseline_ok", base.ok, base.error)
    seed_database(diff_db, diff.seed, functional_rows)

    up1 = alembic_subprocess(
        layout.ini_path,
        "upgrade",
        layout.group_revisions[0],
        artifacts_dir=artifacts,
        name="restart-diff-up1",
    )
    case.add(
        "subprocess_upgrade_phase1_ok",
        up1.ok and up1.copy_inserts == 1,
        up1.to_dict(),
    )
    snap_s1 = _capture(diff_db, diff)
    archived = snap_s1.probes["archived_write"]
    case.add(
        "after_fresh_process_phase1_mid_failure_observable",
        archived.outcome == "fail" and "ck_events_status" in (archived.error_message or ""),
        archived.to_dict(),
    )

    current1 = alembic_subprocess(layout.ini_path, "current")
    case.add(
        "restart_current_reopens_version",
        current1.ok and layout.group_revisions[0] in current1.stdout,
        {"stdout": current1.stdout.strip(), "stderr": current1.stderr[-500:]},
    )

    up_head = alembic_subprocess(
        layout.ini_path,
        "upgrade",
        "head",
        artifacts_dir=artifacts,
        name="restart-diff-uphead",
    )
    case.add(
        "restart_retry_upgrade_head_completes",
        up_head.ok and up_head.copy_inserts == 1,
        up_head.to_dict(),
    )
    snap_s2 = _capture(diff_db, diff)
    archived2 = snap_s2.probes["archived_write"]
    expected_counts = {"active": functional_rows // 2, "new": functional_rows // 2}
    status_counts = dict(
        (row[0], row[1]) for row in snap_s2.queries["status_counts"]
    )
    case.add(
        "data_and_old_queries_intact_after_retry",
        snap_s2.row_count == functional_rows
        and archived2.outcome == "ok"
        and archived2.read_value == "archived"
        and status_counts == expected_counts,
        {
            "row_count": snap_s2.row_count,
            "status_counts": status_counts,
            "archived": archived2.to_dict(),
            "checksum": snap_s2.checksum,
        },
    )

    down_mid = alembic_subprocess(
        layout.ini_path,
        "downgrade",
        layout.group_revisions[0],
        artifacts_dir=artifacts,
        name="restart-diff-downmid",
    )
    case.add(
        "subprocess_downgrade_phase2_reverse_ok",
        down_mid.ok and down_mid.copy_inserts == 1,
        down_mid.to_dict(),
    )
    snap_d1 = _capture(diff_db, diff)
    case.add(
        "reverse_transition_restores_old_check_failure",
        snap_d1.probes["archived_write"].outcome == "fail"
        and any(c["name"] == "ck_events_status" and "'archived'" not in c["expr"]
                for c in snap_d1.checks),
        {"checks": snap_d1.checks,
         "archived": snap_d1.probes["archived_write"].to_dict()},
    )

    down_base = alembic_subprocess(
        layout.ini_path,
        "downgrade",
        layout.baseline_revision,
        artifacts_dir=artifacts,
        name="restart-diff-downbase",
    )
    case.add(
        "subprocess_downgrade_to_baseline_ok",
        down_base.ok and down_base.copy_inserts == 1,
        down_base.to_dict(),
    )
    snap_d0 = _capture(diff_db, diff)
    status_rows = snap_d0.queries.get("status_counts", [])
    status_map = {row[0]: row[1] for row in status_rows}
    old_query_ok = status_map == expected_counts
    case.add(
        "reverse_structure_and_old_queries_reopen",
        snap_d0.exists
        and snap_d0.row_count == functional_rows
        and alembic_version(diff_db) == layout.baseline_revision
        and any(c["name"] == "ck_events_status" and "'new', 'active'" in c["expr"].replace('"', "'")
                for c in snap_d0.checks)
        and old_query_ok
        and snap_d0.probes["archived_write"].outcome == "fail",
        {
            "row_count": snap_d0.row_count,
            "checks": snap_d0.checks,
            "status_counts": status_rows,
            "version": alembic_version(diff_db),
        },
    )

    # --- 4b: hard crash, stale temp, restart recovery, retry --------------
    rec = contracts_mod.build_recovery_scenario()
    rec_dir = restart_dir / "recovery"
    rec_db = rec_dir / "recovery.db"
    rec_layout = render_history(rec_dir / "history", rec, rec_db, tag="recreg")
    rec_base = upgrade_inproc(
        rec_layout.ini_path, "0001", artifacts_dir=artifacts, name="rec-baseline"
    )
    case.add("recovery_baseline_ok", rec_base.ok, rec_base.error)
    seed_database(rec_db, rec.seed, functional_rows)
    snap_before_crash = _capture(rec_db, rec)

    temp_ddl = (
        'CREATE TABLE "_alembic_tmp_tasks" ('
        '"id" INTEGER NOT NULL PRIMARY KEY, '
        '"name" TEXT NOT NULL DEFAULT \'\')'
    )
    copy_sql = (
        'INSERT INTO "_alembic_tmp_tasks" ("id", "name") '
        'SELECT "id", "name" FROM "tasks"'
    )
    crash = _subprocess_python_module(
        "migration_coalescer.recovery",
        "crash-sim",
        "--db",
        str(rec_db),
        "--table",
        "tasks",
        "--temp-ddl",
        temp_ddl,
        "--copy-sql",
        copy_sql,
    )
    case.add(
        "crash_simulator_exited_hard",
        crash.returncode == 2,
        {"returncode": crash.returncode, "stderr_tail": crash.stderr[-500:]},
    )
    tables_after_crash = list_tables(rec_db)
    temps = stale_temp_tables(rec_db)
    temp_count = sqlite3.connect(str(rec_db)).execute(
        'SELECT COUNT(*) FROM "_alembic_tmp_tasks"'
    ).fetchone()[0]
    case.add(
        "crash_leaves_original_and_stale_temp_with_copied_rows",
        "tasks" in tables_after_crash
        and "_alembic_tmp_tasks" in temps
        and temp_count == functional_rows,
        {"tables": tables_after_crash, "temp_rows": temp_count},
    )

    recover_proc = _subprocess_python_module(
        "migration_coalescer.recovery", "recover", "--db", str(rec_db)
    )
    remaining_temps = stale_temp_tables(rec_db)
    case.add(
        "restart_recovery_removes_stale_temp",
        recover_proc.returncode == 0
        and "_alembic_tmp_tasks" in (recover_proc.stdout or "")
        and remaining_temps == [],
        {"stdout": recover_proc.stdout.strip(), "remaining": remaining_temps},
    )

    retry_up = alembic_subprocess(
        rec_layout.ini_path,
        "upgrade",
        "head",
        artifacts_dir=artifacts,
        name="rec-retry-up",
    )
    case.add(
        "retry_after_recovery_completes_one_copy",
        retry_up.ok and retry_up.copy_inserts == 1,
        retry_up.to_dict(),
    )
    snap_after = _capture(rec_db, rec)
    case.add(
        "recovered_data_and_old_query_match_pre_crash",
        snap_after.row_count == functional_rows
        and snap_after.checksum == snap_before_crash.checksum
        and snap_after.queries.get("name_lengths")
        == snap_before_crash.queries.get("name_lengths")
        and any(col["name"] == "name" and (col["type"] or "").upper() == "TEXT"
                for col in snap_after.columns),
        {
            "before_checksum": snap_before_crash.checksum,
            "after_checksum": snap_after.checksum,
            "before_query": snap_before_crash.queries.get("name_lengths"),
            "after_query": snap_after.queries.get("name_lengths"),
            "columns": snap_after.columns,
        },
    )

    rec_down = alembic_subprocess(
        rec_layout.ini_path,
        "downgrade",
        rec_layout.baseline_revision,
        artifacts_dir=artifacts,
        name="rec-retry-down",
    )
    snap_rec_down = _capture(rec_db, rec)
    case.add(
        "recovery_history_reverse_structure_reopens",
        rec_down.ok
        and rec_down.copy_inserts == 1
        and snap_rec_down.row_count == functional_rows
        and snap_rec_down.checksum == snap_before_crash.checksum
        and alembic_version(rec_db) == rec_layout.baseline_revision
        and any(col["name"] == "name" and "VARCHAR(100)" in (col["type"] or "")
                for col in snap_rec_down.columns),
        {"down_result": rec_down.to_dict(), "columns": snap_rec_down.columns,
         "checksum": snap_rec_down.checksum, "version": alembic_version(rec_db)},
    )

    case.metrics = {
        "functional_rows": functional_rows,
        "subprocess_alembic_runs": [
            {"name": "restart-diff-up1", "rc": up1.returncode, "copies": up1.copy_inserts},
            {"name": "restart-diff-uphead", "rc": up_head.returncode, "copies": up_head.copy_inserts},
            {"name": "restart-diff-downmid", "rc": down_mid.returncode, "copies": down_mid.copy_inserts},
            {"name": "restart-diff-downbase", "rc": down_base.returncode, "copies": down_base.copy_inserts},
            {"name": "rec-retry-up", "rc": retry_up.returncode, "copies": retry_up.copy_inserts},
            {"name": "rec-retry-down", "rc": rec_down.returncode, "copies": rec_down.copy_inserts},
        ],
    }
    return case.finalize()


def _case_write_economy(workdir: Path, benchmark_rows: int, threshold: float) -> CaseResult:
    scenario = contracts_mod.build_safe_type_default_pair()
    case = CaseResult(
        case="C5_million_row_single_copy_write_economy",
        title="No-visible-difference change: one copy and <3/4 disk writes at scale",
    )
    layouts_dir = workdir / "benchmark" / "layouts"
    legacy_layout = render_history(
        layouts_dir / "legacy",
        scenario,
        layouts_dir / "legacy.db",
        tag="benchleg",
        groups=None,  # generator output: one batch revision per step -> 2 copies
    )
    coalesced_layout = render_history(
        layouts_dir / "coalesced",
        scenario,
        layouts_dir / "coalesced.db",
        tag="benchcoa",
        groups=[[0, 1]],  # safety-gated merge of the inert pair -> 1 copy
    )

    result = run_write_benchmark(
        scenario,
        legacy_layout,
        coalesced_layout,
        workdir=workdir,
        rows=benchmark_rows,
        threshold=threshold,
    )
    case.add(
        "legacy_performs_two_real_copies",
        result.legacy_copies == 2,
        {"copy_inserts": result.legacy_copies, "trace": result.legacy_trace},
    )
    case.add(
        "coalesced_performs_one_real_copy",
        result.coalesced_copies == 1,
        {"copy_inserts": result.coalesced_copies, "trace": result.coalesced_trace},
    )
    case.add(
        "disk_write_ratio_below_three_quarters",
        result.threshold_met,
        {
            "write_ratio": result.write_ratio,
            "threshold": result.threshold,
            "legacy_wal_bytes": result.legacy_wal_bytes,
            "coalesced_wal_bytes": result.coalesced_wal_bytes,
            "legacy_frames": result.legacy_frames,
            "coalesced_frames": result.coalesced_frames,
            "comparison": (
                f"coalesced {result.coalesced_wal_bytes} bytes / "
                f"legacy {result.legacy_wal_bytes} bytes = {result.write_ratio:.4f} "
                f"(required < {threshold})"
            ),
        },
    )
    case.add(
        "scaled_final_data_checksum_parity",
        result.checksum_equal,
        {"legacy": result.checksum_legacy, "coalesced": result.checksum_coalesced},
    )
    case.metrics = result.to_dict()
    case.detail = {"measurement": "WAL frame bytes with wal_autocheckpoint=0"}
    return case.finalize()


# ---------------------------------------------------------------------------
# Top-level entry
# ---------------------------------------------------------------------------


def run_verification(
    *,
    workdir: Path | str = DEFAULT_WORKDIR,
    report_path: Path | str | None = DEFAULT_REPORT,
    functional_rows: int = 3_000,
    benchmark_rows: int = 1_000_000,
    ratio_threshold: float = 0.75,
    run_benchmark: bool = True,
) -> VerificationReport:
    workdir = Path(workdir)
    # The workdir holds disposable Alembic projects and SQLite databases; a
    # verification run always starts from a clean state so re-runs are exact.
    shutil.rmtree(workdir, ignore_errors=True)
    workdir.mkdir(parents=True, exist_ok=True)

    environment = {
        "python": sys.version.split()[0],
        "python_executable": sys.executable,
        "platform": platform.platform(),
        "sqlite_version": sqlite3.sqlite_version,
        "alembic_version": getattr(alembic, "__version__", "unknown"),
        "sqlalchemy_version": sqlalchemy.__version__,
        "repo_root": str(REPO_ROOT),
        "cwd": str(Path.cwd()),
    }
    report = VerificationReport(
        overall="failed",
        generated_at=datetime.now(timezone.utc).isoformat(),
        environment=environment,
        cases=[],
    )

    case_builders = [
        ("C1", lambda: _case_safe_equivalence(workdir, functional_rows)),
        ("C2", lambda: _case_diff_contract_preserved(workdir, functional_rows)),
        ("C3", lambda: _case_failure_rollback(workdir, functional_rows)),
        ("C4", lambda: _case_restart_retry(workdir, functional_rows)),
    ]
    if run_benchmark:
        case_builders.append(
            ("C5", lambda: _case_write_economy(workdir, benchmark_rows, ratio_threshold))
        )

    for cid, builder in case_builders:
        print(f"[migration_coalescer] running {cid} ...", flush=True)
        try:
            case = builder()
        except Exception as exc:  # noqa: BLE001 - report per-case errors
            case = CaseResult(
                case=f"{cid}_unexpected_error",
                title=f"{cid} harness error",
                status="error",
                checks=[
                    Check(
                        id="exception",
                        ok=False,
                        detail=f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}",
                    )
                ],
            )
            case.finalize()
        report.cases.append(case)
        print(
            f"[migration_coalescer] {cid} -> {case.status} "
            f"({sum(1 for c in case.checks if c.ok)}/{len(case.checks)} checks passed)",
            flush=True,
        )

    report.overall = "passed" if all(c.status == "passed" for c in report.cases) else "failed"

    if report_path is not None:
        written = report.write_json(report_path)
        print(f"[migration_coalescer] report written to {written}", flush=True)
    report.write_json(workdir / "report.json")
    return report


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="migration_coalescer.verify",
        description=(
            "Verify safe-equivalent Alembic/SQLite double-copy coalescing "
            "across upgrade, downgrade, probes, rollback, restart and scale."
        ),
    )
    parser.add_argument("--workdir", default=str(DEFAULT_WORKDIR), help="runtime artifacts dir")
    parser.add_argument("--report", default=str(DEFAULT_REPORT), help="JSON report path")
    parser.add_argument("--functional-rows", type=int, default=3_000)
    parser.add_argument("--rows", type=int, default=1_000_000, help="benchmark row count")
    parser.add_argument("--ratio-threshold", type=float, default=0.75)
    parser.add_argument("--no-benchmark", action="store_true")
    parser.add_argument("--json", action="store_true", help="print probe-style JSON to stdout")
    args = parser.parse_args(argv)

    report = run_verification(
        workdir=args.workdir,
        report_path=args.report,
        functional_rows=args.functional_rows,
        benchmark_rows=args.rows,
        ratio_threshold=args.ratio_threshold,
        run_benchmark=not args.no_benchmark,
    )
    if args.json:
        print(json.dumps(report.to_dict()["probe_cases"], indent=2, default=str))
    print("\n=== verification summary ===")
    for case in report.cases:
        failed = [c for c in case.checks if not c.ok]
        print(f"  [{case.status.upper()}] {case.case} — {len(case.checks)-len(failed)}/{len(case.checks)} checks")
        for check in failed:
            detail = json.dumps(check.detail, default=str) if check.detail is not None else ""
            print(f"      FAIL {check.id}: {detail[:300]}")
    print(f"overall: {report.overall}")
    return 0 if report.overall == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
