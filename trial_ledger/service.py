"""Core trial / formal publication ledger service.

The service is intentionally framework-free (stdlib sqlite3) so the same
implementation runs under pytest, a JSON CLI, or an external scenario driver.

Invariants enforced here
------------------------
1. A trial run has a unique ``run_id``; a human name may repeat and readers
   can always tell equal-named runs apart.
2. Trial outputs are candidate data only. Formal releases are computed solely
   from active sign-off records, one per required area.
3. A formal publication is gated on every required area being signed; the
   gate failure is audited and no release is created.
4. Publication is idempotent per ``(cycle, signed-source fingerprint)`` and
   releases form an append-only edition/change history.
5. Area checks are reused by input fingerprint; recovery only completes the
   missing sign-off step and never recomputes unchanged A inputs.
6. Every trial output and formal release carries a provenance manifest that
   can be traced back to the exact stored input lines.
"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any, Iterable, Sequence

from .errors import (
    SignoffConflictError,
    SignoffRequiredError,
    TrialRunStateError,
    ValidationError,
)
from .store import (
    DEFAULT_DB_PATH,
    REQUIRED_AREAS,
    SCENARIO_ID,
    TRIAL_NAME,
    LedgerStore,
    content_hash,
    hash_short,
    new_id,
    normalize_lines,
    utc_now_iso,
)


def _json_loads(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return default


class TrialLedger:
    """Public facade for the ledger workflow."""

    def __init__(
        self,
        db_path: str | os.PathLike[str] = DEFAULT_DB_PATH,
        *,
        initialize: bool = True,
    ):
        self.db_path = str(db_path)
        self.store = LedgerStore(self.db_path)
        if initialize:
            self.store.initialize_schema()

    # ------------------------------------------------------------------ life
    def close(self) -> None:
        self.store.close()

    def __enter__(self) -> "TrialLedger":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @classmethod
    def in_memory(cls) -> "TrialLedger":
        return cls(":memory:")

    def mark_scenario(self, scenario_id: str = SCENARIO_ID) -> None:
        """Tag the database as the GSB1109-PERSONAL-63106 narrative world.

        The tag enables the story-specific checks in :meth:`verify`; generic
        integrity checks always run regardless of the tag.
        """
        self.store.conn.execute(
            "INSERT INTO meta(key, value) VALUES ('scenario_id', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (scenario_id,),
        )

    # ------------------------------------------------------------------ audit
    def _log(
        self,
        op_kind: str,
        *,
        cycle_id: str | None = None,
        ref_type: str | None = None,
        ref_id: str | None = None,
        result: str = "ok",
        detail: dict[str, Any] | None = None,
        occurred_at: str | None = None,
        pid: int | None = None,
    ) -> None:
        self.store.conn.execute(
            """
            INSERT INTO operation_log
                (op_kind, cycle_id, ref_type, ref_id, result, detail_json,
                 occurred_at, pid)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                op_kind,
                cycle_id,
                ref_type,
                ref_id,
                result,
                json.dumps(detail, ensure_ascii=False) if detail is not None else None,
                occurred_at or utc_now_iso(),
                pid if pid is not None else os.getpid(),
            ),
        )

    def operations(self, op_kind: str | None = None, limit: int = 200) -> list[dict]:
        if op_kind:
            rows = self.store.fetch_all(
                "SELECT * FROM operation_log WHERE op_kind = ? "
                "ORDER BY op_id DESC LIMIT ?",
                (op_kind, limit),
            )
        else:
            rows = self.store.fetch_all(
                "SELECT * FROM operation_log ORDER BY op_id DESC LIMIT ?", (limit,)
            )
        result = []
        for row in rows:
            item = dict(row)
            item["detail"] = _json_loads(item.pop("detail_json", None), None)
            result.append(item)
        return result

    # ------------------------------------------------------------------ inputs
    def receive_input(
        self,
        cycle_id: str,
        area_code: str,
        lines: Sequence[Any],
        *,
        input_id: str | None = None,
        source_kind: str = "received",
        source_ref: str | None = None,
        received_at: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Store an immutable received input bundle with its line detail."""
        normalized = normalize_lines(lines)
        fingerprint = content_hash(
            {"cycle_id": cycle_id, "area_code": area_code, "lines": normalized}
        )
        total = sum(line["amount"] for line in normalized)
        received_at = received_at or utc_now_iso()
        input_id = input_id or f"IN-{area_code}-{hash_short(fingerprint)}"

        existing = self.get_input(input_id)
        if existing is not None:
            return existing

        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO input_bundle
                    (input_id, cycle_id, area_code, source_kind, source_ref,
                     received_at, payload_hash, line_count, total_value, note,
                     created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    input_id,
                    cycle_id,
                    area_code,
                    source_kind,
                    source_ref,
                    received_at,
                    fingerprint,
                    len(normalized),
                    total,
                    note,
                    utc_now_iso(),
                ),
            )
            conn.executemany(
                """
                INSERT INTO input_line
                    (input_id, line_no, segment_ref, metric, amount, payload_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        input_id,
                        line["line_no"],
                        line["segment_ref"],
                        line["metric"],
                        line["amount"],
                        json.dumps(line, ensure_ascii=False),
                    )
                    for line in normalized
                ],
            )
        self._log(
            "input_received",
            cycle_id=cycle_id,
            ref_type="input_bundle",
            ref_id=input_id,
            detail={
                "area_code": area_code,
                "total_value": total,
                "line_count": len(normalized),
                "payload_hash": fingerprint,
                "source_ref": source_ref,
            },
            occurred_at=received_at,
        )
        return self.get_input(input_id)  # type: ignore[return-value]

    def get_input(self, input_id: str) -> dict[str, Any] | None:
        row = self.store.fetch_one(
            "SELECT * FROM input_bundle WHERE input_id = ?", (input_id,)
        )
        if row is None:
            return None
        bundle = dict(row)
        line_rows = self.store.fetch_all(
            "SELECT * FROM input_line WHERE input_id = ? ORDER BY line_no",
            (input_id,),
        )
        bundle["lines"] = [
            _json_loads(line["payload_json"], dict(line)) for line in line_rows
        ]
        return bundle

    def list_inputs(
        self, cycle_id: str | None = None, area_code: str | None = None
    ) -> list[dict[str, Any]]:
        """List received input bundles (the areas the night analysis may see)."""
        sql = "SELECT * FROM input_bundle WHERE 1 = 1"
        params: list[Any] = []
        if cycle_id is not None:
            sql += " AND cycle_id = ?"
            params.append(cycle_id)
        if area_code is not None:
            sql += " AND area_code = ?"
            params.append(area_code)
        sql += " ORDER BY received_at, input_id"
        return [dict(row) for row in self.store.fetch_all(sql, params)]

    # ------------------------------------------------------------------ checks
    def record_check(
        self,
        cycle_id: str,
        area_code: str,
        input_id: str,
        *,
        checker: str = "night-checker",
        checked_at: str | None = None,
        result_value: int | None = None,
        run_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Verify an input fingerprint.

        Repeated calls for the same ``(area, input hash)`` reuse the original
        check record instead of producing a new verification result.
        """
        bundle = self.get_input(input_id)
        if bundle is None:
            raise ValidationError(f"unknown input bundle: {input_id}")
        fingerprint = bundle["payload_hash"]
        value = bundle["total_value"] if result_value is None else result_value
        checked_at = checked_at or utc_now_iso()
        check_id = f"CHK-{area_code}-{hash_short(fingerprint, 10)}"

        existing = self.store.fetch_one(
            "SELECT * FROM area_check WHERE area_code = ? AND input_hash = ?",
            (area_code, fingerprint),
        )
        if existing is not None:
            check = self._check_dict(existing)
            check["reused"] = True
            self._log(
                "check_reuse",
                cycle_id=cycle_id,
                ref_type="area_check",
                ref_id=check["check_id"],
                result="reused",
                detail={
                    "area_code": area_code,
                    "input_id": input_id,
                    "input_hash": fingerprint,
                    "result_value": value,
                },
                occurred_at=checked_at,
            )
            return check

        self.store.conn.execute(
            """
            INSERT INTO area_check
                (check_id, cycle_id, area_code, input_hash, input_id, run_id,
                 status, coverage_lines, result_value, checker, checked_at,
                 detail_json)
            VALUES (?, ?, ?, ?, ?, ?, 'verified', ?, ?, ?, ?, ?)
            """,
            (
                check_id,
                cycle_id,
                area_code,
                fingerprint,
                input_id,
                run_id,
                bundle["line_count"],
                value,
                checker,
                checked_at,
                json.dumps(
                    detail
                    or {
                        "coverage": {
                            "lines": bundle["line_count"],
                            "areas": 1,
                            "segments": len(bundle["lines"]),
                        }
                    },
                    ensure_ascii=False,
                ),
            ),
        )
        self._log(
            "check_verified",
            cycle_id=cycle_id,
            ref_type="area_check",
            ref_id=check_id,
            detail={
                "area_code": area_code,
                "input_id": input_id,
                "result_value": value,
                "checker": checker,
            },
            occurred_at=checked_at,
        )
        check = self.get_check(check_id)
        assert check is not None
        check["reused"] = False
        return check

    def get_check(self, check_id: str) -> dict[str, Any] | None:
        row = self.store.fetch_one(
            "SELECT * FROM area_check WHERE check_id = ?", (check_id,)
        )
        return self._check_dict(row) if row is not None else None

    def _check_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        check = dict(row)
        check["detail"] = _json_loads(check.pop("detail_json", None), None)
        return check

    def latest_check(
        self, cycle_id: str, area_code: str
    ) -> dict[str, Any] | None:
        row = self.store.fetch_one(
            "SELECT * FROM area_check WHERE cycle_id = ? AND area_code = ? "
            "ORDER BY checked_at DESC, check_id DESC LIMIT 1",
            (cycle_id, area_code),
        )
        return self._check_dict(row) if row is not None else None

    # ------------------------------------------------------------------ trials
    def start_trial(
        self,
        name: str = TRIAL_NAME,
        cycle_id: str = "",
        *,
        run_id: str | None = None,
        pid: int | None = None,
        note: str | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        run_id = run_id or new_id("TR")
        created_at = created_at or utc_now_iso()
        self.store.conn.execute(
            """
            INSERT INTO trial_run
                (run_id, name, cycle_id, status, pid, note, created_at,
                 finished_at)
            VALUES (?, ?, ?, 'running', ?, ?, ?, NULL)
            """,
            (run_id, name, cycle_id, pid if pid is not None else os.getpid(), note, created_at),
        )
        self._log(
            "trial_start",
            cycle_id=cycle_id or None,
            ref_type="trial_run",
            ref_id=run_id,
            detail={"name": name},
            occurred_at=created_at,
        )
        return self.get_trial_run(run_id)  # type: ignore[return-value]

    def complete_trial(
        self,
        run_id: str,
        area_specs: dict[str, dict[str, Any]],
        *,
        completed_at: str | None = None,
    ) -> dict[str, Any]:
        """Persist per-area outputs for a started trial run.

        ``area_specs`` maps an area code to ``{"input_id": ..., "value":
        optional override, "check": bool, "checker": ...}``.
        """
        run = self.get_trial_run(run_id)
        if run is None:
            raise ValidationError(f"unknown trial run: {run_id}")
        if run["status"] != "running":
            raise TrialRunStateError(
                f"trial run {run_id} is {run['status']}; only running runs complete"
            )
        completed_at = completed_at or utc_now_iso()
        produced: dict[str, int] = {}

        for area_code, spec in area_specs.items():
            input_id = spec.get("input_id")
            bundle = self.get_input(input_id) if input_id else None
            if bundle is None:
                raise ValidationError(
                    f"trial {run_id} area {area_code}: unknown input {input_id!r}"
                )
            value = spec.get("value", bundle["total_value"])
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValidationError(
                    f"trial {run_id} area {area_code}: value must be an integer"
                )

            check_info = None
            state = "computed"
            if spec.get("check"):
                check_info = self.record_check(
                    run["cycle_id"],
                    area_code,
                    input_id,
                    checker=spec.get("checker", "night-checker"),
                    checked_at=spec.get("checked_at", completed_at),
                    result_value=value,
                    run_id=run_id,
                )
                if check_info["status"] == "verified":
                    state = "checked"

            self.store.conn.execute(
                """
                INSERT INTO trial_result
                    (run_id, area_code, input_id, input_hash, value, state,
                     coverage_lines, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    area_code,
                    input_id,
                    bundle["payload_hash"],
                    value,
                    state,
                    bundle["line_count"],
                    completed_at,
                ),
            )
            artifact_id = f"ART-TR-{run_id}-{area_code}"
            provenance = {
                "artifact_kind": "trial_output",
                "run_id": run_id,
                "name": run["name"],
                "area_code": area_code,
                "value": value,
                "state": state,
                "check": (
                    {
                        "check_id": check_info["check_id"],
                        "reused": check_info.get("reused", False),
                    }
                    if check_info
                    else None
                ),
                "input": self._provenance_input(bundle),
            }
            self.store.conn.execute(
                """
                INSERT OR IGNORE INTO artifact
                    (artifact_id, artifact_kind, ref_type, ref_id, name, value,
                     cycle_id, created_at, provenance_json)
                VALUES (?, 'trial_output', 'trial_result', ?, ?, ?, ?, ?, ?)
                """,
                (
                    artifact_id,
                    f"{run_id}:{area_code}",
                    f"试算出件 {run['name']} / {area_code}",
                    value,
                    run["cycle_id"],
                    completed_at,
                    json.dumps(provenance, ensure_ascii=False),
                ),
            )
            produced[area_code] = value

        self.store.conn.execute(
            "UPDATE trial_run SET status = 'completed', finished_at = ? "
            "WHERE run_id = ?",
            (completed_at, run_id),
        )
        self._log(
            "trial_complete",
            cycle_id=run["cycle_id"] or None,
            ref_type="trial_run",
            ref_id=run_id,
            detail={"name": run["name"], "areas": produced},
            occurred_at=completed_at,
        )
        return self.get_trial_run(run_id)  # type: ignore[return-value]

    def run_trial(
        self,
        name: str = TRIAL_NAME,
        cycle_id: str = "",
        area_specs: dict[str, dict[str, Any]] | None = None,
        *,
        run_id: str | None = None,
        pid: int | None = None,
        created_at: str | None = None,
        completed_at: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Start and complete a trial in one call."""
        run = self.start_trial(
            name,
            cycle_id,
            run_id=run_id,
            pid=pid,
            note=note,
            created_at=created_at,
        )
        if area_specs:
            run = self.complete_trial(
                run["run_id"], area_specs, completed_at=completed_at
            )
        return run

    def mark_trial_exited(
        self, run_id: str, *, reason: str | None = None, at: str | None = None
    ) -> dict[str, Any]:
        run = self.get_trial_run(run_id)
        if run is None:
            raise ValidationError(f"unknown trial run: {run_id}")
        at = at or utc_now_iso()
        self.store.conn.execute(
            "UPDATE trial_run SET status = 'exited', finished_at = ? "
            "WHERE run_id = ? AND status = 'running'",
            (at, run_id),
        )
        self._log(
            "trial_exit",
            cycle_id=run["cycle_id"] or None,
            ref_type="trial_run",
            ref_id=run_id,
            result="exited",
            detail={"reason": reason or "process exited before completion"},
            occurred_at=at,
        )
        return self.get_trial_run(run_id)  # type: ignore[return-value]

    def recover_interrupted(
        self, cycle_id: str | None = None, *, at: str | None = None
    ) -> list[str]:
        """Reconcile runs left ``running`` by a process exit.

        Completed runs (including the durable A=3 trial) are untouched and
        remain queryable.
        """
        if cycle_id is None:
            rows = self.store.fetch_all(
                "SELECT run_id FROM trial_run WHERE status = 'running' ORDER BY created_at"
            )
        else:
            rows = self.store.fetch_all(
                "SELECT run_id FROM trial_run WHERE status = 'running' "
                "AND cycle_id = ? ORDER BY created_at",
                (cycle_id,),
            )
        reconciled: list[str] = []
        for row in rows:
            self.mark_trial_exited(
                row["run_id"], reason="recovered after process interruption", at=at
            )
            reconciled.append(row["run_id"])
        if reconciled:
            self._log(
                "recover_interrupted",
                cycle_id=cycle_id,
                result="ok",
                detail={"reconciled_runs": reconciled},
                occurred_at=at,
            )
        return reconciled

    def list_trial_runs(
        self, *, name: str | None = None, cycle_id: str | None = None
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM trial_run WHERE 1 = 1"
        params: list[Any] = []
        if name is not None:
            sql += " AND name = ?"
            params.append(name)
        if cycle_id is not None:
            sql += " AND cycle_id = ?"
            params.append(cycle_id)
        sql += " ORDER BY created_at ASC, run_id ASC"
        runs = [self._run_dict(row) for row in self.store.fetch_all(sql, params)]
        for run in runs:
            result_rows = self.store.fetch_all(
                "SELECT * FROM trial_result WHERE run_id = ? ORDER BY area_code",
                (run["run_id"],),
            )
            run["results"] = [dict(row) for row in result_rows]
        return runs

    def get_trial_run(self, run_id: str) -> dict[str, Any] | None:
        row = self.store.fetch_one(
            "SELECT * FROM trial_run WHERE run_id = ?", (run_id,)
        )
        if row is None:
            return None
        run = self._run_dict(row)
        result_rows = self.store.fetch_all(
            "SELECT * FROM trial_result WHERE run_id = ? ORDER BY area_code",
            (run_id,),
        )
        run["results"] = [dict(item) for item in result_rows]
        return run

    def _run_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return dict(row)

    # ----------------------------------------------------------------- signoff
    def sign_area(
        self,
        cycle_id: str,
        area_code: str,
        value: int,
        *,
        signed_by: str,
        input_id: str,
        signoff_id: str | None = None,
        document_no: str | None = None,
        signed_at: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Record the authoritative sign-off for one area.

        A repeated sign-off for the same cycle/area/input/value is idempotent
        and returns the existing record with ``reused=True``.
        """
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValidationError(f"sign-off value must be an integer, got {value!r}")
        bundle = self.get_input(input_id)
        if bundle is None:
            raise ValidationError(f"unknown input bundle: {input_id}")
        signed_at = signed_at or utc_now_iso()

        active = self.store.fetch_one(
            "SELECT * FROM signoff WHERE cycle_id = ? AND area_code = ? "
            "AND status = 'signed'",
            (cycle_id, area_code),
        )
        if active is not None:
            existing = self._signoff_dict(active)
            if (
                existing["value"] == value
                and existing["input_hash"] == bundle["payload_hash"]
            ):
                existing["reused"] = True
                self._log(
                    "sign_reuse",
                    cycle_id=cycle_id,
                    ref_type="signoff",
                    ref_id=existing["signoff_id"],
                    result="reused",
                    detail={"area_code": area_code, "value": value},
                    occurred_at=signed_at,
                )
                return existing
            raise SignoffConflictError(
                f"area {area_code} in cycle {cycle_id} already signed as "
                f"{existing['value']} ({existing['signoff_id']}); cannot sign "
                f"again as {value}"
            )

        signoff_id = signoff_id or (
            f"SIGN-{cycle_id}-{area_code}-{hash_short(bundle['payload_hash'], 8)}"
        )
        try:
            self.store.conn.execute(
                """
                INSERT INTO signoff
                    (signoff_id, cycle_id, area_code, value, input_id,
                     input_hash, document_no, signed_by, signed_at, status,
                     note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'signed', ?, ?)
                """,
                (
                    signoff_id,
                    cycle_id,
                    area_code,
                    value,
                    input_id,
                    bundle["payload_hash"],
                    document_no,
                    signed_by,
                    signed_at,
                    note,
                    utc_now_iso(),
                ),
            )
        except sqlite3.IntegrityError as exc:  # pragma: no cover - race guard
            raise SignoffConflictError(
                f"sign-off conflict for {cycle_id}/{area_code}: {exc}"
            ) from exc

        self._log(
            "sign",
            cycle_id=cycle_id,
            ref_type="signoff",
            ref_id=signoff_id,
            detail={
                "area_code": area_code,
                "value": value,
                "signed_by": signed_by,
                "document_no": document_no,
                "input_id": input_id,
            },
            occurred_at=signed_at,
        )
        signoff = self.get_signoff(signoff_id)
        assert signoff is not None
        signoff["reused"] = False
        return signoff

    def get_signoff(self, signoff_id: str) -> dict[str, Any] | None:
        row = self.store.fetch_one(
            "SELECT * FROM signoff WHERE signoff_id = ?", (signoff_id,)
        )
        return self._signoff_dict(row) if row is not None else None

    def _signoff_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return dict(row)

    def active_signoffs(self, cycle_id: str) -> dict[str, dict[str, Any]]:
        rows = self.store.fetch_all(
            "SELECT * FROM signoff WHERE cycle_id = ? AND status = 'signed'",
            (cycle_id,),
        )
        return {row["area_code"]: self._signoff_dict(row) for row in rows}

    # ------------------------------------------------------------------- gate
    def evaluate_gate(
        self, cycle_id: str, required_areas: Sequence[str] = REQUIRED_AREAS
    ) -> dict[str, Any]:
        signed = self.active_signoffs(cycle_id)
        missing = [area for area in required_areas if area not in signed]
        return {
            "cycle_id": cycle_id,
            "required_areas": list(required_areas),
            "signed": signed,
            "missing": missing,
            "ready": not missing,
        }

    def provisional_trial_values(self, cycle_id: str) -> dict[str, list[dict]]:
        """Trial candidate values for a cycle, explicitly marked provisional.

        This view exists so guards/audits can prove trial data was seen but
        never consumed by a formal job.
        """
        runs = self.list_trial_runs(cycle_id=cycle_id)
        by_area: dict[str, list[dict]] = {}
        for run in runs:
            for result in run["results"]:
                by_area.setdefault(result["area_code"], []).append(
                    {
                        "run_id": run["run_id"],
                        "name": run["name"],
                        "value": result["value"],
                        "state": result["state"],
                        "status": run["status"],
                        "provisional": True,
                    }
                )
        return by_area

    # ---------------------------------------------------------------- publish
    def publish_formal(
        self,
        cycle_id: str,
        *,
        published_by: str = "formal-job",
        published_at: str | None = None,
        required_areas: Sequence[str] = REQUIRED_AREAS,
    ) -> dict[str, Any]:
        """Publish the next formal edition for a fully signed cycle.

        Raises :class:`SignoffRequiredError` (and records a blocked audit row)
        when any required area lacks an active sign-off. Idempotent for the
        same signed source set.
        """
        gate = self.evaluate_gate(cycle_id, required_areas)
        if not gate["ready"]:
            self._log(
                "publish_blocked",
                cycle_id=cycle_id,
                ref_type="formal_release",
                result="blocked",
                detail={
                    "missing": gate["missing"],
                    "signed_areas": sorted(gate["signed"]),
                    "trial_provisional_values": self.provisional_trial_values(cycle_id),
                    "reason": (
                        "formal summary requires an active sign-off for every "
                        "required area; trial/provisional values are not evidence"
                    ),
                },
            )
            raise SignoffRequiredError(cycle_id, gate["missing"], gate["signed"])

        components: list[dict[str, Any]] = []
        for area_code in required_areas:
            signoff = gate["signed"][area_code]
            bundle = self.get_input(signoff["input_id"])
            if bundle is None:  # pragma: no cover - foreign key guarantees
                raise ValidationError(
                    f"sign-off {signoff['signoff_id']} references missing input "
                    f"{signoff['input_id']}"
                )
            components.append(
                {
                    "area_code": area_code,
                    "value": signoff["value"],
                    "signoff_id": signoff["signoff_id"],
                    "document_no": signoff["document_no"],
                    "signed_by": signoff["signed_by"],
                    "signed_at": signoff["signed_at"],
                    "input_id": signoff["input_id"],
                    "input_hash": signoff["input_hash"],
                    "input_total": bundle["total_value"],
                    "line_count": bundle["line_count"],
                    "lines": bundle["lines"],
                }
            )
        total = sum(component["value"] for component in components)
        source_hash = content_hash(
            {
                "cycle_id": cycle_id,
                "areas": [
                    (
                        component["area_code"],
                        component["signoff_id"],
                        component["value"],
                        component["input_hash"],
                    )
                    for component in components
                ],
            }
        )
        idempotency_key = f"publish:{cycle_id}:{source_hash}"

        existing = self.store.fetch_one(
            "SELECT * FROM formal_release WHERE idempotency_key = ?",
            (idempotency_key,),
        )
        if existing is not None:
            release = self._release_dict(existing)
            release["already_published"] = True
            self._log(
                "publish_idempotent",
                cycle_id=cycle_id,
                ref_type="formal_release",
                ref_id=str(release["release_id"]),
                result="ok",
                detail={"edition": release["edition"], "total": release["total"]},
            )
            return release

        published_at = published_at or utc_now_iso()
        summary = {"cycle_id": cycle_id, "total": total, "components": components}

        with self.store.transaction() as conn:
            duplicate = conn.execute(
                "SELECT release_id FROM formal_release WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if duplicate is not None:  # pragma: no cover - race guard
                release = self.get_release(duplicate["release_id"])
                assert release is not None
                release["already_published"] = True
                return release

            previous = conn.execute(
                "SELECT * FROM formal_release ORDER BY edition DESC LIMIT 1"
            ).fetchone()
            edition = (previous["edition"] + 1) if previous is not None else 1
            cursor = conn.execute(
                """
                INSERT INTO formal_release
                    (edition, cycle_id, total, source_hash, idempotency_key,
                     status, published_at, published_by, summary_json, note)
                VALUES (?, ?, ?, ?, ?, 'published', ?, ?, ?, NULL)
                """,
                (
                    edition,
                    cycle_id,
                    total,
                    source_hash,
                    idempotency_key,
                    published_at,
                    published_by,
                    json.dumps(summary, ensure_ascii=False),
                ),
            )
            release_id = int(cursor.lastrowid)
            from_total = previous["total"] if previous is not None else None
            change_kind = "transition" if previous is not None else "initial"
            conn.execute(
                """
                INSERT INTO formal_change
                    (from_release_id, to_release_id, from_total, to_total,
                     change_kind, cycle_id, occurred_at, idempotency_key)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    previous["release_id"] if previous is not None else None,
                    release_id,
                    from_total,
                    total,
                    change_kind,
                    cycle_id,
                    published_at,
                    f"change:to:{release_id}",
                ),
            )
            artifact_id = f"ART-FORMAL-{release_id}"
            conn.execute(
                """
                INSERT INTO artifact
                    (artifact_id, artifact_kind, ref_type, ref_id, name, value,
                     cycle_id, created_at, provenance_json)
                VALUES (?, 'formal_publication', 'formal_release', ?, ?, ?, ?, ?, ?)
                """,
                (
                    artifact_id,
                    str(release_id),
                    f"正式刊物 第{edition}版（刊载 {total}）",
                    total,
                    cycle_id,
                    published_at,
                    json.dumps(
                        {
                            "artifact_kind": "formal_publication",
                            "release_id": release_id,
                            "edition": edition,
                            "cycle_id": cycle_id,
                            "total": total,
                            "components": [
                                {
                                    k: v
                                    for k, v in component.items()
                                    if k != "lines"
                                }
                                | {"line_refs": component["lines"]}
                                for component in components
                            ],
                        },
                        ensure_ascii=False,
                    ),
                ),
            )

        self._log(
            "publish",
            cycle_id=cycle_id,
            ref_type="formal_release",
            ref_id=str(release_id),
            detail={
                "edition": edition,
                "total": total,
                "transition": [from_total, total],
                "areas": [c["area_code"] for c in components],
            },
            occurred_at=published_at,
        )
        release = self.get_release(release_id)
        assert release is not None
        release["already_published"] = False
        release["transition"] = {
            "kind": change_kind,
            "from_release_id": previous["release_id"] if previous is not None else None,
            "from_total": from_total,
            "to_release_id": release_id,
            "to_total": total,
        }
        return release

    def run_formal_job(
        self,
        cycle_id: str,
        *,
        job_id: str | None = None,
        published_by: str = "formal-job",
        required_areas: Sequence[str] = REQUIRED_AREAS,
    ) -> dict[str, Any]:
        """Simulate a running formal job.

        The job reads only signed confirmations. When the gate is closed it
        returns a structured ``blocked`` result instead of consuming trial
        provisional values.
        """
        job_id = job_id or new_id("JOB")
        self._log(
            "formal_job_start",
            cycle_id=cycle_id,
            ref_type="formal_job",
            ref_id=job_id,
            detail={"pid": os.getpid(), "source": "active_signoffs_only"},
        )
        try:
            release = self.publish_formal(
                cycle_id,
                published_by=published_by,
                required_areas=required_areas,
            )
        except SignoffRequiredError as exc:
            self._log(
                "formal_job_blocked",
                cycle_id=cycle_id,
                ref_type="formal_job",
                ref_id=job_id,
                result="blocked",
                detail={"missing": exc.missing},
            )
            return {
                "job_id": job_id,
                "status": "blocked",
                "cycle_id": cycle_id,
                "missing": exc.missing,
                "used_trial_data": False,
            }
        self._log(
            "formal_job_published",
            cycle_id=cycle_id,
            ref_type="formal_job",
            ref_id=job_id,
            result="ok",
            detail={"release_id": release["release_id"], "total": release["total"]},
        )
        return {
            "job_id": job_id,
            "status": "published",
            "cycle_id": cycle_id,
            "release": release,
        }

    # ----------------------------------------------------------------- recovery
    def recover(
        self,
        cycle_id: str,
        *,
        required_areas: Sequence[str] = REQUIRED_AREAS,
        at: str | None = None,
    ) -> dict[str, Any]:
        """Resume a cycle after interruption.

        Reconciles dead trial runs, reports per-area sign-off/check state,
        reuses existing A verification results, and only publishes once the
        missing B sign-off has arrived. It never fabricates a sign-off.
        """
        reconciled = self.recover_interrupted(cycle_id=cycle_id, at=at)
        gate = self.evaluate_gate(cycle_id, required_areas)

        area_status: list[dict[str, Any]] = []
        missing: list[str] = []
        reused_checks: list[dict[str, Any]] = []
        for area_code in required_areas:
            signoff = gate["signed"].get(area_code)
            check = self.latest_check(cycle_id, area_code)
            check_reused = bool(check)
            if check is not None:
                check["reused"] = True
                reused_checks.append(
                    {
                        "area_code": area_code,
                        "check_id": check["check_id"],
                        "input_hash": check["input_hash"],
                        "result_value": check["result_value"],
                    }
                )
            if signoff is None:
                missing.append(area_code)
            area_status.append(
                {
                    "area_code": area_code,
                    "signed": signoff is not None,
                    "signoff_id": signoff["signoff_id"] if signoff else None,
                    "signed_value": signoff["value"] if signoff else None,
                    "check_id": check["check_id"] if check else None,
                    "check_reused": check_reused,
                }
            )

        plan: dict[str, Any] = {
            "cycle_id": cycle_id,
            "reconciled_runs": reconciled,
            "areas": area_status,
            "reused_checks": reused_checks,
            "missing_signoffs": missing,
            "ready": not missing,
            "published": False,
            "publication": None,
        }
        if not missing:
            plan["publication"] = self.publish_formal(cycle_id, published_at=at)
            plan["published"] = True
        self._log(
            "recover",
            cycle_id=cycle_id,
            result="ok" if not missing else "pending",
            detail={
                "reconciled_runs": reconciled,
                "missing_signoffs": missing,
                "reused_check_ids": [c["check_id"] for c in reused_checks],
                "published": plan["published"],
            },
            occurred_at=at,
        )
        return plan

    # -------------------------------------------------------------------- reads
    def current_formal(self) -> dict[str, Any] | None:
        row = self.store.fetch_one(
            "SELECT * FROM formal_release ORDER BY edition DESC LIMIT 1"
        )
        return self._release_dict(row) if row is not None else None

    def get_release(self, release_id: int) -> dict[str, Any] | None:
        row = self.store.fetch_one(
            "SELECT * FROM formal_release WHERE release_id = ?", (release_id,)
        )
        return self._release_dict(row) if row is not None else None

    def _release_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        release = dict(row)
        release["summary"] = _json_loads(release.pop("summary_json", None), None)
        return release

    def formal_history(self) -> dict[str, Any]:
        releases = [
            self._release_dict(row)
            for row in self.store.fetch_all(
                "SELECT * FROM formal_release ORDER BY edition ASC"
            )
        ]
        changes = [
            dict(row)
            for row in self.store.fetch_all(
                "SELECT * FROM formal_change ORDER BY change_id ASC"
            )
        ]
        return {"releases": releases, "changes": changes}

    def formal_transitions(self) -> list[dict[str, Any]]:
        return [
            {
                "from_total": row["from_total"],
                "to_total": row["to_total"],
                "kind": row["change_kind"],
                "cycle_id": row["cycle_id"],
                "occurred_at": row["occurred_at"],
            }
            for row in self.store.fetch_all(
                "SELECT * FROM formal_change WHERE change_kind = 'transition' "
                "ORDER BY change_id"
            )
        ]

    def night_view(
        self, cycle_id: str, *, name: str | None = TRIAL_NAME
    ) -> dict[str, Any]:
        """Reader view for night analysis: trials plus live confirmation state."""
        runs = self.list_trial_runs(cycle_id=cycle_id, name=name)
        for run in runs:
            for result in run["results"]:
                signoff = self.store.fetch_one(
                    "SELECT * FROM signoff WHERE cycle_id = ? AND area_code = ? "
                    "AND status = 'signed'",
                    (cycle_id, result["area_code"]),
                )
                if signoff is not None:
                    result["confirmation"] = {
                        "status": "signed",
                        "value": signoff["value"],
                        "signoff_id": signoff["signoff_id"],
                        "signed_by": signoff["signed_by"],
                        "signed_at": signoff["signed_at"],
                    }
                else:
                    result["confirmation"] = {
                        "status": "unconfirmed",
                        "value": None,
                        "signoff_id": None,
                    }
        gate = self.evaluate_gate(cycle_id)
        return {
            "cycle_id": cycle_id,
            "trial_name": name,
            "runs": runs,
            "gate": {
                "required_areas": gate["required_areas"],
                "missing": gate["missing"],
                "ready": gate["ready"],
            },
            "current_formal": self.current_formal(),
        }

    # ---------------------------------------------------------------- provenance
    def list_artifacts(
        self, artifact_kind: str | None = None, cycle_id: str | None = None
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM artifact WHERE 1 = 1"
        params: list[Any] = []
        if artifact_kind:
            sql += " AND artifact_kind = ?"
            params.append(artifact_kind)
        if cycle_id:
            sql += " AND cycle_id = ?"
            params.append(cycle_id)
        sql += " ORDER BY created_at, artifact_id"
        artifacts = []
        for row in self.store.fetch_all(sql, params):
            item = dict(row)
            item["provenance"] = _json_loads(item.pop("provenance_json", None), None)
            artifacts.append(item)
        return artifacts

    def get_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        row = self.store.fetch_one(
            "SELECT * FROM artifact WHERE artifact_id = ?", (artifact_id,)
        )
        if row is None:
            return None
        item = dict(row)
        item["provenance"] = _json_loads(item.pop("provenance_json", None), None)
        return item

    @staticmethod
    def _provenance_input(bundle: dict[str, Any]) -> dict[str, Any]:
        return {
            "input_id": bundle["input_id"],
            "cycle_id": bundle["cycle_id"],
            "area_code": bundle["area_code"],
            "source_kind": bundle["source_kind"],
            "source_ref": bundle["source_ref"],
            "received_at": bundle["received_at"],
            "payload_hash": bundle["payload_hash"],
            "total_value": bundle["total_value"],
            "line_count": bundle["line_count"],
            "lines": bundle["lines"],
        }

    def trace_trial_result(self, run_id: str, area_code: str) -> dict[str, Any]:
        run = self.get_trial_run(run_id)
        if run is None:
            raise ValidationError(f"unknown trial run: {run_id}")
        result = next(
            (item for item in run["results"] if item["area_code"] == area_code),
            None,
        )
        if result is None:
            raise ValidationError(
                f"trial {run_id} has no output for area {area_code}"
            )
        bundle = self.get_input(result["input_id"]) if result.get("input_id") else None
        check = self.store.fetch_one(
            "SELECT * FROM area_check WHERE area_code = ? AND input_hash = ?",
            (area_code, result["input_hash"]),
        )
        return {
            "artifact_kind": "trial_output",
            "run": {
                key: run[key]
                for key in (
                    "run_id",
                    "name",
                    "cycle_id",
                    "status",
                    "created_at",
                    "finished_at",
                    "pid",
                )
            },
            "result": result,
            "input": self._provenance_input(bundle) if bundle else None,
            "check": self._check_dict(check) if check is not None else None,
            "artifact": self.get_artifact(f"ART-TR-{run_id}-{area_code}"),
        }

    def trace_formal_release(self, release_id: int) -> dict[str, Any]:
        release = self.get_release(release_id)
        if release is None:
            raise ValidationError(f"unknown formal release: {release_id}")
        traced_components = []
        for component in release["summary"]["components"]:
            bundle = self.get_input(component["input_id"])
            traced_components.append(
                {**component, "input": self._provenance_input(bundle) if bundle else None}
            )
        return {
            "artifact_kind": "formal_publication",
            "release": {
                key: release[key]
                for key in (
                    "release_id",
                    "edition",
                    "cycle_id",
                    "total",
                    "source_hash",
                    "idempotency_key",
                    "published_at",
                    "published_by",
                )
            },
            "components": traced_components,
            "artifact": self.get_artifact(f"ART-FORMAL-{release_id}"),
        }

    def trace_artifact(self, artifact_id: str) -> dict[str, Any]:
        artifact = self.get_artifact(artifact_id)
        if artifact is None:
            raise ValidationError(f"unknown artifact: {artifact_id}")
        if artifact["artifact_kind"] == "formal_publication":
            return self.trace_formal_release(int(artifact["ref_id"]))
        run_id, area_code = artifact["ref_id"].split(":", 1)
        return self.trace_trial_result(run_id, area_code)

    # ------------------------------------------------------------------ verify
    def verify(self) -> list[dict[str, Any]]:
        """Run read-only acceptance checks; each item is ``{name, passed, detail}``."""
        checks: list[dict[str, Any]] = []

        def add(name: str, passed: bool, detail: Any = None) -> None:
            checks.append({"name": name, "passed": bool(passed), "detail": detail})

        table_names = {
            row[0]
            for row in self.store.fetch_all(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        required_tables = {
            "input_bundle",
            "input_line",
            "trial_run",
            "trial_result",
            "area_check",
            "signoff",
            "formal_release",
            "formal_change",
            "artifact",
            "operation_log",
        }
        add(
            "schema: all ledger tables present",
            required_tables.issubset(table_names),
            sorted(required_tables - table_names) or "all present",
        )

        history = self.formal_history()
        releases = history["releases"]
        editions = [r["edition"] for r in releases]
        add(
            "formal: editions are unique and contiguous",
            editions == list(range(1, len(editions) + 1)),
            editions,
        )
        idem_keys = [r["idempotency_key"] for r in releases]
        add(
            "formal: idempotency keys unique",
            len(idem_keys) == len(set(idem_keys)),
            idem_keys,
        )

        transitions = self.formal_transitions()
        for index, change in enumerate(history["changes"]):
            if change["change_kind"] == "transition":
                prev = next(
                    (r for r in releases if r["release_id"] == change["from_release_id"]),
                    None,
                )
                nxt = next(
                    (r for r in releases if r["release_id"] == change["to_release_id"]),
                    None,
                )
                add(
                    f"formal: change #{change['change_id']} matches consecutive releases",
                    prev is not None
                    and nxt is not None
                    and prev["total"] == change["from_total"]
                    and nxt["total"] == change["to_total"],
                    {
                        "from": change["from_total"],
                        "to": change["to_total"],
                        "cycle_id": change["cycle_id"],
                    },
                )

        # Every published release is fully backed by active sign-offs + inputs.
        backing_ok = True
        backing_detail: list[dict[str, Any]] = []
        for release in releases:
            components = release["summary"]["components"]
            component_ok = True
            for component in components:
                signoff = self.get_signoff(component["signoff_id"])
                bundle = self.get_input(component["input_id"])
                if (
                    signoff is None
                    or signoff["status"] != "signed"
                    or signoff["value"] != component["value"]
                    or bundle is None
                    or bundle["payload_hash"] != component["input_hash"]
                ):
                    component_ok = False
                if bundle is None or len(bundle["lines"]) == 0:
                    component_ok = False
            recomputed = sum(c["value"] for c in components)
            if recomputed != release["total"]:
                component_ok = False
            backing_ok = backing_ok and component_ok
            backing_detail.append(
                {
                    "edition": release["edition"],
                    "total": release["total"],
                    "recomputed": recomputed,
                    "backed": component_ok,
                }
            )
        add(
            "formal: every release is backed by signed inputs and recomputes",
            backing_ok,
            backing_detail,
        )

        # Trial results always reference stored inputs.
        orphan_results = self.store.fetch_all(
            """
            SELECT tr.run_id, tr.area_code, tr.input_id
            FROM trial_result tr
            LEFT JOIN input_bundle ib ON ib.input_id = tr.input_id
            WHERE ib.input_id IS NULL
            """
        )
        add(
            "trial: every result references a stored input bundle",
            not orphan_results,
            [dict(row) for row in orphan_results],
        )

        # Equal-named runs keep distinct identities.
        same_name_groups = self.store.fetch_all(
            """
            SELECT name, COUNT(*) AS run_count,
                   COUNT(DISTINCT run_id) AS distinct_run_ids,
                   COUNT(DISTINCT created_at) AS distinct_created_at
            FROM trial_run GROUP BY name HAVING run_count > 1
            """
        )
        identity_ok = all(
            row["run_count"] == row["distinct_run_ids"] for row in same_name_groups
        )
        add(
            "identity: equal-named trial runs have distinct run ids",
            identity_ok,
            [dict(row) for row in same_name_groups],
        )

        # Check fingerprints are unique per area.
        duplicate_checks = self.store.fetch_all(
            """
            SELECT area_code, input_hash, COUNT(*) AS n
            FROM area_check GROUP BY area_code, input_hash HAVING n > 1
            """
        )
        add(
            "reuse: one check record per area input fingerprint",
            not duplicate_checks,
            [dict(row) for row in duplicate_checks],
        )

        # Narrative-specific acceptance checks for GSB1109-PERSONAL-63106.
        scenario_row = self.store.fetch_one(
            "SELECT value FROM meta WHERE key = 'scenario_id'"
        )
        if scenario_row is not None and scenario_row["value"] == "GSB1109-PERSONAL-63106":
            self._narrative_checks(checks, releases, transitions)

        return checks

    def _narrative_checks(
        self,
        checks: list[dict[str, Any]],
        releases: list[dict[str, Any]],
        transitions: list[dict[str, Any]],
    ) -> None:
        def add(name: str, passed: bool, detail: Any = None) -> None:
            checks.append({"name": name, "passed": bool(passed), "detail": detail})

        totals = [r["total"] for r in releases]
        add(
            "story: formal edition sequence is exactly 6 -> 8",
            totals == [6, 8],
            totals,
        )
        add(
            "story: exactly one 6 to 8 release transition",
            len(transitions) == 1
            and transitions[0]["from_total"] == 6
            and transitions[0]["to_total"] == 8,
            transitions,
        )

        view = self.night_view("night-20261212")
        runs_by_id = {run["run_id"]: run for run in view["runs"]}
        main_run = runs_by_id.get("TR-NIGHT-0001")
        add(
            "story: interrupted trial still exposes A = 3",
            main_run is not None
            and main_run["status"] == "completed"
            and any(
                r["area_code"] == "A" and r["value"] == 3 for r in main_run["results"]
            ),
            {
                "run_id": "TR-NIGHT-0001",
                "results": (main_run or {}).get("results"),
            },
        )
        b_temp = None
        if main_run is not None:
            b_temp = next(
                (r for r in main_run["results"] if r["area_code"] == "B"), None
            )
        b_temp_input = self.get_input("IN-NIGHT-B-TEMP")
        b_final_signoff = self.store.fetch_one(
            "SELECT * FROM signoff WHERE cycle_id = 'night-20261212' "
            "AND area_code = 'B' AND status = 'signed'"
        )
        temp_consumed_by_signoff = self.store.fetch_one(
            "SELECT signoff_id FROM signoff WHERE input_id = 'IN-NIGHT-B-TEMP'"
        )
        add(
            "story: B temporary trial output 4 is preserved and never signed",
            b_temp is not None
            and b_temp["value"] == 4
            and b_temp["input_id"] == "IN-NIGHT-B-TEMP"
            and b_temp_input is not None
            and b_temp_input["total_value"] == 4
            and temp_consumed_by_signoff is None
            and b_final_signoff is not None
            and b_final_signoff["value"] == 5
            and b_final_signoff["input_id"] == "IN-NIGHT-B-FINAL",
            {
                "temp_trial_value": b_temp["value"] if b_temp else None,
                "temp_input_total": b_temp_input["total_value"] if b_temp_input else None,
                "temp_input_used_by_signoff": (
                    temp_consumed_by_signoff["signoff_id"]
                    if temp_consumed_by_signoff is not None
                    else None
                ),
                "final_signoff_value": (
                    b_final_signoff["value"] if b_final_signoff is not None else None
                ),
                "final_signoff_input": (
                    b_final_signoff["input_id"] if b_final_signoff is not None else None
                ),
                "note": "the point-in-time 'unconfirmed' state is recorded in "
                "trace 02-trial-view-initial and 06-state-after-interruption",
            },
        )
        a_signoff = self.store.fetch_one(
            "SELECT * FROM signoff WHERE cycle_id = 'night-20261212' "
            "AND area_code = 'A' AND status = 'signed'"
        )
        a_bundle = self.get_input("IN-NIGHT-A")
        add(
            "story: A coverage and original input are unchanged (value 3)",
            a_signoff is not None
            and a_signoff["value"] == 3
            and a_bundle is not None
            and a_bundle["total_value"] == 3
            and a_signoff["input_hash"] == a_bundle["payload_hash"],
            {
                "signoff_value": a_signoff["value"] if a_signoff else None,
                "input_total": a_bundle["total_value"] if a_bundle else None,
                "lines": a_bundle["lines"] if a_bundle else None,
            },
        )

        decoy = runs_by_id.get("TR-NIGHT-0002")
        decoy_a = (
            next((r for r in decoy["results"] if r["area_code"] == "A"), None)
            if decoy is not None
            else None
        )
        same_name_runs = [r for r in view["runs"] if r["name"] == TRIAL_NAME]
        add(
            "story: same-name decoy trial with A = 7 is a distinct run",
            decoy is not None
            and decoy["name"] == TRIAL_NAME
            and decoy["run_id"] != "TR-NIGHT-0001"
            and decoy_a is not None
            and decoy_a["value"] == 7
            and len({r["run_id"] for r in same_name_runs}) >= 2,
            [
                {
                    "run_id": r["run_id"],
                    "name": r["name"],
                    "created_at": r["created_at"],
                    "a_value": next(
                        (x["value"] for x in r["results"] if x["area_code"] == "A"),
                        None,
                    ),
                }
                for r in same_name_runs
            ],
        )

        new_release = next((r for r in releases if r["total"] == 8), None)
        decoy_hash = (
            decoy_a["input_hash"] if decoy_a is not None else None
        )
        borrowed = (
            new_release is not None
            and decoy_hash is not None
            and decoy_hash in new_release["source_hash"]
        )
        component_hashes = set()
        if new_release is not None:
            component_hashes = {
                c["input_hash"] for c in new_release["summary"]["components"]
            }
        add(
            "story: current formal never borrows the A = 7 trial",
            new_release is not None
            and new_release["total"] == 8
            and decoy_hash not in component_hashes
            and not borrowed,
            {
                "release_total": new_release["total"] if new_release else None,
                "component_input_hashes": sorted(component_hashes),
                "decoy_input_hash": decoy_hash,
            },
        )

        a_checks = self.store.fetch_all(
            "SELECT check_id, COUNT(*) AS n FROM area_check "
            "WHERE cycle_id = 'night-20261212' AND area_code = 'A' "
            "GROUP BY check_id"
        )
        a_fingerprint_rows = self.store.fetch_all(
            "SELECT COUNT(*) AS n FROM area_check WHERE area_code = 'A' "
            "AND input_hash = ?",
            (a_bundle["payload_hash"] if a_bundle else "",),
        )
        add(
            "story: A verification result is reused (single fingerprint record)",
            len(a_checks) >= 1 and a_fingerprint_rows[0]["n"] == 1,
            [dict(row) for row in a_checks],
        )

        blocked = self.store.fetch_all(
            "SELECT op_kind, result, detail_json FROM operation_log "
            "WHERE op_kind IN ('publish_blocked', 'formal_job_blocked')"
        )
        add(
            "story: unsigned temporary B was guarded from formal publication",
            len(blocked) >= 1,
            [dict(row) for row in blocked],
        )
