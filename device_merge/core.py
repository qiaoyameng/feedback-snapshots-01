from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import urllib.parse
from collections.abc import Iterable
from pathlib import Path
from typing import Any

BASE_CLOCK = "2026-12-12T09:00:00Z"
DEFAULT_EFFECTIVE_AT = "2026-12-12T10:00:00Z"
REF_TYPES = ("maintenance", "inspection", "acceptance")

# The seed's business references, recorded independently of the live tables so
# verify can prove that a merge moved references instead of losing them.
EXPECTED_BUSINESS_REFS: dict[str, tuple[str, ...]] = {
    "A": ("WO-A-100", "WO-A-OLD-77", "ACC-A-001", "ACC-A-OLD-002"),
    "B": (
        "WO-B-200",
        "WO-B-OLD-88",
        "WO-B-OLD-89",
        "INSP-B-300",
        "INSP-B-OLD-99",
        "ACC-B-003",
        "ACC-B-OLD-004",
    ),
    "CP-NAME": ("ACC-CP-005", "ACC-CP-006"),
    "ONE-SIDED": (),
}


class ToolError(Exception):
    """A validation or state error that is safe to show to an operator."""

    def __init__(self, message: str, payload: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.payload = payload or {}

    def as_dict(self) -> dict[str, Any]:
        return {"ok": False, "error": self.message, **self.payload}


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def write_json(path: str | os.PathLike[str], value: Any) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(dumps(value), encoding="utf-8")


def _uri(path: str | os.PathLike[str], mode: str) -> str:
    resolved = Path(path).expanduser().resolve()
    return f"file:{urllib.parse.quote(str(resolved))}?mode={mode}"


def connect(path: str | os.PathLike[str], *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(
            _uri(path, "ro"), uri=True, timeout=15, isolation_level=None
        )
    else:
        Path(path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=15, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _rows(rows: Iterable[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    found = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return found is not None


def _ensure_schema(conn: sqlite3.Connection) -> None:
    if _table_exists(conn, "merge_candidate"):
        return
    sql = (Path(__file__).with_name("schema.sql")).read_text(encoding="utf-8")
    conn.executescript(sql)


def initialize(path: str | os.PathLike[str], *, force: bool = False) -> dict[str, Any]:
    db_path = Path(path).expanduser().resolve()
    if db_path.exists() and db_path.stat().st_size:
        if not force:
            raise ToolError(
                f"database already exists: {db_path}; pass --force to rebuild it",
                {"database": str(db_path)},
            )
        db_path.unlink()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(db_path) + suffix)
        if sidecar.exists():
            sidecar.unlink()
    conn = connect(db_path)
    try:
        _ensure_schema(conn)
        conn.executescript((Path(__file__).with_name("seed.sql")).read_text(encoding="utf-8"))
    finally:
        conn.close()
    return {"ok": True, "database": str(db_path), "dataset_version": dataset_version(db_path)}


def dataset_version(path: str | os.PathLike[str]) -> str | None:
    conn = connect(path, readonly=True)
    try:
        if not _table_exists(conn, "meta"):
            return None
        row = conn.execute("SELECT value FROM meta WHERE key='dataset_version'").fetchone()
        return row["value"] if row else None
    finally:
        conn.close()


def _device(conn: sqlite3.Connection, device_id: int | None) -> dict[str, Any] | None:
    if device_id is None:
        return None
    row = conn.execute(
        "SELECT id, device_no, display_name, plant_code, source_system, status, merged_into_id "
        "FROM device WHERE id=?",
        (device_id,),
    ).fetchone()
    return _row(row)


def _references(conn: sqlite3.Connection, device_ids: list[int]) -> list[dict[str, Any]]:
    if not device_ids:
        return []
    placeholders = ",".join("?" for _ in device_ids)
    rows: list[dict[str, Any]] = []
    for ref_type in REF_TYPES:
        if ref_type == "acceptance":
            extra = ", status, superseded_by"
        else:
            extra = ", NULL AS status, NULL AS superseded_by"
        query = (
            f"SELECT '{ref_type}' AS ref_type, id, business_ref, device_id, "
            f"period_start, period_end{extra} FROM {ref_type} "
            f"WHERE device_id IN ({placeholders})"
        )
        rows.extend(_rows(conn.execute(query, device_ids)))
    rows.sort(key=lambda item: (item["ref_type"], item["period_start"], item["business_ref"]))
    return rows


def _overlaps(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return left["period_start"] < right["period_end"] and right["period_start"] < left["period_end"]


def _group_row(conn: sqlite3.Connection, group_code: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM merge_candidate WHERE group_code=?", (group_code,)
    ).fetchone()
    if row is None:
        raise ToolError(f"unknown merge group: {group_code}", {"group_code": group_code})
    return dict(row)


def _confirmation(conn: sqlite3.Connection, group_code: str) -> dict[str, Any] | None:
    return _row(
        conn.execute(
            "SELECT * FROM signed_confirmation WHERE group_code=? ORDER BY id DESC LIMIT 1",
            (group_code,),
        ).fetchone()
    )


def _mappings(conn: sqlite3.Connection, group_code: str) -> list[dict[str, Any]]:
    return _rows(
        conn.execute(
            "SELECT * FROM device_mapping WHERE group_code=? ORDER BY id", (group_code,)
        )
    )


def _accepted_request(conn: sqlite3.Connection, group_code: str) -> dict[str, Any] | None:
    return _row(
        conn.execute(
            "SELECT * FROM merge_request WHERE group_code=? AND status='accepted' "
            "ORDER BY id DESC LIMIT 1",
            (group_code,),
        ).fetchone()
    )


def _applied_request(conn: sqlite3.Connection, group_code: str) -> dict[str, Any] | None:
    return _row(
        conn.execute(
            "SELECT * FROM merge_request WHERE group_code=? AND status='applied' "
            "ORDER BY id DESC LIMIT 1",
            (group_code,),
        ).fetchone()
    )


def _plan_moves(
    references: list[dict[str, Any]], retired_id: int
) -> list[dict[str, Any]]:
    return [dict(ref) for ref in references if ref["device_id"] == retired_id]


def _conflicts(
    references: list[dict[str, Any]], canonical_id: int, retired_id: int
) -> list[dict[str, Any]]:
    conflicts: list[dict[str, Any]] = []
    for ref_type in REF_TYPES:
        same_type = [
            ref
            for ref in references
            if ref["ref_type"] == ref_type
            and ref["device_id"] in (canonical_id, retired_id)
            and (ref_type != "acceptance" or ref.get("status") == "active")
        ]
        for index, left in enumerate(same_type):
            for right in same_type[index + 1 :]:
                if left["device_id"] == right["device_id"]:
                    continue
                if _overlaps(left, right):
                    key = f"{ref_type}_conflict"
                    conflicts.append(
                        {
                            "kind": key,
                            "period_start": max(left["period_start"], right["period_start"]),
                            "period_end": min(left["period_end"], right["period_end"]),
                            "refs": [
                                {
                                    "ref_type": ref_type,
                                    "id": ref["id"],
                                    "business_ref": ref["business_ref"],
                                    "device_id": ref["device_id"],
                                    "status": ref.get("status"),
                                }
                                for ref in (left, right)
                            ],
                            "business_refs": [left["business_ref"], right["business_ref"]],
                        }
                    )
    return conflicts


def _retain_decision(
    conflicts: list[dict[str, Any]], retain_acceptance_ref: str | None
) -> tuple[dict[str, Any] | None, str | None]:
    """Return (conflict decision, validation error).

    An acceptance conflict without an explicit retain decision is never
    resolved implicitly.  With a decision, exactly one of the two reported
    business refs is retained and the other is superseded.
    """
    if not conflicts:
        if retain_acceptance_ref:
            return None, "retain decision given but this group has no acceptance conflict"
        return None, None
    if len(conflicts) != 1:
        return None, "only one conflicting acceptance slot is supported per group"
    conflict = conflicts[0]
    if conflict["kind"] != "acceptance_conflict":
        return None, "non-acceptance period conflict blocks the group"
    refs = conflict["business_refs"]
    if not retain_acceptance_ref:
        return None, "acceptance conflict requires an explicit retained business_ref"
    if retain_acceptance_ref not in refs:
        return None, (
            f"retained business_ref {retain_acceptance_ref!r} is not one of the "
            f"conflicting refs {refs}"
        )
    kept = retain_acceptance_ref
    superseded = refs[0] if refs[1] == kept else refs[1]
    return {
        "action": "retain_one_supersede_other",
        "retained_business_ref": kept,
        "superseded_business_ref": superseded,
        "business_refs": refs,
    }, None


def preflight_group(
    conn: sqlite3.Connection,
    group_code: str,
    *,
    retain_acceptance_ref: str | None = None,
) -> dict[str, Any]:
    group_code = group_code.strip().upper()
    group = _group_row(conn, group_code)
    canonical = _device(conn, group["device_a_id"])
    retired = _device(conn, group["device_b_id"])
    confirmation = _confirmation(conn, group_code)
    mappings = _mappings(conn, group_code)

    device_ids = [item for item in (group["device_a_id"], group["device_b_id"]) if item]
    references = _references(conn, device_ids)
    will_merge = bool(
        confirmation
        and confirmation["decision"] == "same_device"
        and confirmation["canonical_device_id"] == group["device_a_id"]
        and confirmation["retired_device_id"] == group["device_b_id"]
    )
    conflicts = (
        _conflicts(references, group["device_a_id"], group["device_b_id"])
        if will_merge
        else []
    )
    decision, decision_error = _retain_decision(conflicts, retain_acceptance_ref)
    accepted = _accepted_request(conn, group_code)
    applied = _applied_request(conn, group_code)

    findings: list[str] = []
    required_decision: str | None = None
    requires_approval_ref = True
    can_apply = False
    planned_moves: list[dict[str, Any]] = []

    if applied:
        status = "already_applied"
        findings.append(f"request {applied['request_id']} already applied")
        requires_approval_ref = False
    elif (canonical or {}).get("status") == "merged" or (retired or {}).get("status") == "merged":
        status = "state_inconsistent"
        findings.append("a participating device is already merged without an applied request")
    elif not confirmation:
        if "cross_plant" in group["relation_hint"]:
            status = "independent_no_merge"
            findings.append("cross-plant equal display number only; no signed confirmation")
        elif "mapping_only_one_side" in group["relation_hint"]:
            status = "pending_manual_check"
            findings.append("mapping has only one side; no signed confirmation")
            required_decision = "complete or approve a two-sided mapping"
        else:
            status = "pending_manual_check"
            findings.append("no signed confirmation for this pair")
            required_decision = "signed confirmation or explicit independent decision"
        requires_approval_ref = False
    elif confirmation["decision"] != "same_device":
        status = "independent_no_merge"
        findings.append("signed confirmation says the numbers are not the same device")
        requires_approval_ref = False
    elif (
        confirmation["canonical_device_id"] != group["device_a_id"]
        or confirmation["retired_device_id"] != group["device_b_id"]
    ):
        status = "state_inconsistent"
        findings.append("signed confirmation direction does not match the candidate pair")
    else:
        planned_moves = _plan_moves(references, group["device_b_id"])
        if decision_error:
            status = "blocked_pending_decision"
            findings.append(decision_error)
            required_decision = (
                "explicit retain decision naming one conflicting acceptance business_ref"
            )
        elif conflicts:
            status = "ready_with_retain"
            findings.append(
                "acceptance conflict resolved by approved retain decision: "
                f"{decision['retained_business_ref']} retained, "
                f"{decision['superseded_business_ref']} superseded"
            )
            can_apply = True
            required_decision = "none (retain decision supplied)"
        else:
            status = "ready"
            findings.append("signed confirmation, no period conflicts")
            can_apply = True

    if accepted and not applied and status in {"ready", "ready_with_retain"}:
        findings.append(f"request {accepted['request_id']} is accepted and awaiting apply")

    counts: dict[str, int] = {}
    for ref in references:
        counts[ref["ref_type"]] = counts.get(ref["ref_type"], 0) + 1

    return {
        "group_code": group_code,
        "relation_hint": group["relation_hint"],
        "note": group["note"],
        "status": status,
        "can_apply": can_apply,
        "requires_approval_ref": requires_approval_ref,
        "required_decision": required_decision,
        "canonical": canonical,
        "retired": retired,
        "confirmation": confirmation,
        "mappings": mappings,
        "reference_counts": dict(sorted(counts.items())),
        "references": references,
        "planned_moves": planned_moves,
        "period_conflicts": conflicts,        "acceptance_conflicts": [
            conflict for conflict in conflicts if conflict["kind"] == "acceptance_conflict"
        ],
        "retain_decision": decision,
        "findings": findings,
    }


def preflight(
    path: str | os.PathLike[str],
    *,
    group_code: str | None = None,
    retain_acceptance_ref: str | None = None,
    effective_at: str = DEFAULT_EFFECTIVE_AT,
) -> dict[str, Any]:
    conn = connect(path, readonly=True)
    try:
        groups = (
            [_group_row(conn, group_code.strip().upper())["group_code"]]
            if group_code
            else [
                row["group_code"]
                for row in conn.execute(
                    "SELECT group_code FROM merge_candidate ORDER BY id"
                )
            ]
        )
        results = [
            preflight_group(conn, code, retain_acceptance_ref=retain_acceptance_ref)
            for code in groups
        ]
    finally:
        conn.close()
    ready = [item["group_code"] for item in results if item["can_apply"]]
    blocked = [item["group_code"] for item in results if not item["can_apply"]]
    return {
        "ok": True,
        "dataset_version": _dataset_version_ro(path),
        "effective_at": effective_at,
        "groups": results,
        "summary": {
            "ready": ready,
            "not_ready": blocked,
            "acceptance_conflict_groups": [
                item["group_code"]
                for item in results
                if item["acceptance_conflicts"]
            ],
        },
    }


def _dataset_version_ro(path: str | os.PathLike[str]) -> str | None:
    try:
        return dataset_version(path)
    except sqlite3.Error:
        return None


def request_merge(
    path: str | os.PathLike[str],
    *,
    group_code: str,
    approval_ref: str,
    approved_by: str,
    request_id: str | None = None,
    retain_acceptance_ref: str | None = None,
    effective_at: str = DEFAULT_EFFECTIVE_AT,
    submitted_at: str = BASE_CLOCK,
) -> dict[str, Any]:
    if not approval_ref.strip():
        raise ToolError("approval reference is required")
    group_code = group_code.strip().upper()
    conn = connect(path)
    try:
        _ensure_schema(conn)
        pf = preflight_group(
            conn, group_code, retain_acceptance_ref=retain_acceptance_ref
        )
        if not pf["can_apply"]:
            raise ToolError(
                "group is not ready for a merge request",
                {"preflight": pf},
            )
        if request_id is None:
            digest = hashlib.sha256(
                f"{group_code}|{approval_ref}|{retain_acceptance_ref}".encode()
            ).hexdigest()[:10]
            request_id = f"REQ-{group_code}-{digest}"
        existing = conn.execute(
            "SELECT * FROM merge_request WHERE request_id=?", (request_id,)
        ).fetchone()
        if existing:
            return {
                "ok": True,
                "created": False,
                "request": dict(existing),
                "preflight": pf,
            }
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO merge_request "
                "(request_id, group_code, status, submitted_at, approved_by, "
                "approval_ref, retain_acceptance_ref, effective_at) "
                "VALUES (?, ?, 'accepted', ?, ?, ?, ?, ?)",
                (
                    request_id,
                    group_code,
                    submitted_at,
                    approved_by,
                    approval_ref,
                    retain_acceptance_ref,
                    effective_at,
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        row = conn.execute(
            "SELECT * FROM merge_request WHERE request_id=?", (request_id,)
        ).fetchone()
    finally:
        conn.close()
    return {"ok": True, "created": True, "request": dict(row), "preflight": pf}


def _check_ready_for_apply(
    conn: sqlite3.Connection, request: dict[str, Any]
) -> dict[str, Any]:
    pf = preflight_group(
        conn,
        request["group_code"],
        retain_acceptance_ref=request["retain_acceptance_ref"],
    )
    if not pf["can_apply"]:
        raise ToolError(
            "requested group is no longer ready to apply",
            {"request": request, "preflight": pf},
        )
    if pf["status"] == "ready_with_retain":
        if not request.get("approval_ref"):
            raise ToolError("retain decision requires a separate approval reference")
        if not pf["retain_decision"]:
            raise ToolError("retain decision is missing from preflight")
        if pf["retain_decision"]["retained_business_ref"] != request.get(
            "retain_acceptance_ref"
        ):
            raise ToolError("request retain decision does not match current preflight")
    return pf


def _close_history(
    conn: sqlite3.Connection,
    ref_type: str,
    ref_id: int,
    old_device: dict[str, Any],
    effective_at: str,
    batch_id: int,
) -> None:
    open_rows = conn.execute(
        "SELECT * FROM reference_history WHERE ref_type=? AND ref_id=? "
        "AND valid_to IS NULL ORDER BY id",
        (ref_type, ref_id),
    ).fetchall()
    if not open_rows:
        conn.execute(
            "INSERT INTO reference_history "
            "(ref_type, ref_id, device_id, device_no_snapshot, valid_from, "
            "valid_to, valid_from_batch_id, valid_to_batch_id) "
            "VALUES (?, ?, ?, ?, '1970-01-01T00:00:00Z', ?, NULL, ?)",
            (
                ref_type,
                ref_id,
                old_device["id"],
                old_device["device_no"],
                effective_at,
                batch_id,
            ),
        )
    else:
        conn.execute(
            "UPDATE reference_history SET valid_to=?, valid_to_batch_id=? "
            "WHERE ref_type=? AND ref_id=? AND valid_to IS NULL",
            (effective_at, batch_id, ref_type, ref_id),
        )


def _open_history(
    conn: sqlite3.Connection,
    ref_type: str,
    ref_id: int,
    new_device: dict[str, Any],
    effective_at: str,
    batch_id: int,
) -> None:
    conn.execute(
        "INSERT INTO reference_history "
        "(ref_type, ref_id, device_id, device_no_snapshot, valid_from, valid_to, "
        "valid_from_batch_id, valid_to_batch_id) "
        "VALUES (?, ?, ?, ?, ?, NULL, ?, NULL)",
        (
            ref_type,
            ref_id,
            new_device["id"],
            new_device["device_no"],
            effective_at,
            batch_id,
        ),
    )


def _move_reference(
    conn: sqlite3.Connection,
    ref: dict[str, Any],
    old_device: dict[str, Any],
    new_device: dict[str, Any],
    effective_at: str,
    batch_id: int,
) -> None:
    conn.execute(
        f"UPDATE {ref['ref_type']} SET device_id=? WHERE id=?",
        (new_device["id"], ref["id"]),
    )
    _close_history(conn, ref["ref_type"], ref["id"], old_device, effective_at, batch_id)
    _open_history(conn, ref["ref_type"], ref["id"], new_device, effective_at, batch_id)


def apply_request(
    path: str | os.PathLike[str],
    *,
    request_id: str,
    ready_file: str | os.PathLike[str] | None = None,
    continue_file: str | os.PathLike[str] | None = None,
    disconnect_before_commit: bool = False,
    pause_timeout: float = 60.0,
) -> dict[str, Any]:
    conn = connect(path)
    committed = False
    batch_id: int | None = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        request_row = conn.execute(
            "SELECT * FROM merge_request WHERE request_id=?", (request_id,)
        ).fetchone()
        if request_row is None:
            raise ToolError(f"unknown merge request: {request_id}")
        request = dict(request_row)
        if request["status"] == "applied":
            conn.execute("ROLLBACK")
            batch = conn.execute(
                "SELECT * FROM merge_batch WHERE request_id=? ORDER BY id DESC LIMIT 1",
                (request_id,),
            ).fetchone()
            return {
                "ok": True,
                "already_applied": True,
                "request": request,
                "batch": _row(batch),
            }
        if request["status"] != "accepted":
            raise ToolError(f"request status is {request['status']!r}, not accepted")

        pf = _check_ready_for_apply(conn, request)
        effective_at = request["effective_at"]
        canonical = pf["canonical"]
        retired = pf["retired"]
        assert canonical is not None and retired is not None
        planned_moves = pf["planned_moves"]
        decision = pf["retain_decision"]
        summary = {
            "group_code": pf["group_code"],
            "canonical_device": {
                "id": canonical["id"],
                "device_no": canonical["device_no"],
            },
            "retired_device": {
                "id": retired["id"],
                "device_no": retired["device_no"],
            },
            "moved_business_refs": [
                {"ref_type": ref["ref_type"], "business_ref": ref["business_ref"]}
                for ref in planned_moves
            ],
            "retained_business_ref": decision["retained_business_ref"] if decision else None,
            "superseded_business_ref": decision["superseded_business_ref"] if decision else None,
        }
        cursor = conn.execute(
            "INSERT INTO merge_batch "
            "(request_id, group_code, status, approved_by, approved_at, "
            "effective_at, approval_ref, retain_acceptance_ref, summary_json, created_at) "
            "VALUES (?, ?, 'applied', ?, ?, ?, ?, ?, ?, ?)",
            (
                request_id,
                pf["group_code"],
                request["approved_by"],
                request["submitted_at"],
                effective_at,
                request.get("approval_ref"),
                request.get("retain_acceptance_ref"),
                json.dumps(summary, ensure_ascii=False, sort_keys=True),
                BASE_CLOCK,
            ),
        )
        batch_id = int(cursor.lastrowid)

        if decision:
            retained_ref = decision["retained_business_ref"]
            superseded_ref = decision["superseded_business_ref"]
            kept = conn.execute(
                "SELECT id FROM acceptance WHERE business_ref=?", (retained_ref,)
            ).fetchone()
            dropped = conn.execute(
                "SELECT id FROM acceptance WHERE business_ref=?", (superseded_ref,)
            ).fetchone()
            if kept is None or dropped is None:
                raise ToolError("retain decision references an unknown acceptance row")
            conn.execute(
                "UPDATE acceptance SET status='superseded', superseded_by=?, "
                "superseded_at=?, superseded_by_batch_id=? WHERE id=?",
                (kept["id"], effective_at, batch_id, dropped["id"]),
            )

        for ref in planned_moves:
            old_device = _device(conn, ref["device_id"])
            if old_device is None:
                raise ToolError(f"missing old device for {ref['business_ref']}")
            _move_reference(
                conn, ref, old_device, canonical, effective_at, batch_id
            )

        conn.execute(
            "UPDATE device SET status='merged', merged_into_id=? WHERE id=?",
            (canonical["id"], retired["id"]),
        )
        conn.execute(
            "UPDATE merge_request SET status='applied' WHERE request_id=?",
            (request_id,),
        )

        if ready_file:
            write_json(
                ready_file,
                {
                    "ok": True,
                    "phase": "writes_done_not_committed",
                    "request_id": request_id,
                    "batch_id": batch_id,
                    "effective_at": effective_at,
                },
            )
        if disconnect_before_commit:
            os._exit(17)
        if continue_file:
            deadline = time.monotonic() + pause_timeout
            while not Path(continue_file).exists():
                if time.monotonic() > deadline:
                    raise ToolError("timed out waiting for continue file")
                time.sleep(0.05)

        conn.execute("COMMIT")
        committed = True
        result = {
            "ok": True,
            "already_applied": False,
            "request_id": request_id,
            "batch_id": batch_id,
            "effective_at": effective_at,
            "summary": summary,
        }
    except Exception:
        if not committed:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    finally:
        conn.close()
    return result


def live_read(
    path: str | os.PathLike[str], *, group_code: str | None = None
) -> dict[str, Any]:
    conn = connect(path, readonly=True)
    try:
        groups = _select_groups(conn, group_code)
        output = []
        for group in groups:
            ids = [
                item
                for item in (group["device_a_id"], group["device_b_id"])
                if item is not None
            ]
            refs = _references(conn, ids)
            output.append(
                {
                    "group_code": group["group_code"],
                    "devices": [_device(conn, device_id) for device_id in ids],
                    "references": refs,
                }
            )
        requests = _rows(
            conn.execute(
                "SELECT * FROM merge_request ORDER BY id"
            )
        )
        batches = _rows(
            conn.execute("SELECT * FROM merge_batch ORDER BY id")
        )
    finally:
        conn.close()
    return {"ok": True, "groups": output, "requests": requests, "batches": batches}


def _select_groups(
    conn: sqlite3.Connection, group_code: str | None
) -> list[dict[str, Any]]:
    if group_code:
        code = group_code.strip().upper()
        row = conn.execute(
            "SELECT * FROM merge_candidate WHERE group_code=?", (code,)
        ).fetchone()
        if row is None:
            raise ToolError(f"unknown merge group: {group_code}")
        return [dict(row)]
    return _rows(conn.execute("SELECT * FROM merge_candidate ORDER BY id"))


def historical_report(
    path: str | os.PathLike[str],
    *,
    as_of: str,
    group_code: str | None = None,
) -> dict[str, Any]:
    conn = connect(path, readonly=True)
    try:
        groups = _select_groups(conn, group_code)
        output: list[dict[str, Any]] = []
        for group in groups:
            ids = [
                item
                for item in (group["device_a_id"], group["device_b_id"])
                if item is not None
            ]
            placeholders = ",".join("?" for _ in ids)
            history = _rows(
                conn.execute(
                    "SELECT h.* FROM reference_history h "
                    f"WHERE h.device_id IN ({placeholders}) "
                    "AND h.valid_from<=? AND (h.valid_to IS NULL OR h.valid_to>?) "
                    "ORDER BY h.ref_type, h.ref_id, h.valid_from",
                    (*ids, as_of, as_of),
                )
            )
            # Report by business ref, not by current attachment: after a merge
            # the old slot still resolves to the original number.
            #
            # Only facts that were already true at ``as_of`` are emitted.  The
            # later close of an open version (valid_to, current device status)
            # is deliberately omitted so rerunning the same --as-of query after
            # a merge or a rollback produces the same document.
            grouped: dict[tuple[str, int], dict[str, Any]] = {}
            for item in history:
                key = (item["ref_type"], item["ref_id"])
                entry = grouped.setdefault(
                    key,
                    {
                        "ref_type": item["ref_type"],
                        "ref_id": item["ref_id"],
                        "business_ref": _business_ref(
                            conn, item["ref_type"], item["ref_id"]
                        ),
                        "versions": [],
                    },
                )
                entry["versions"].append(
                    {
                        "device_id": item["device_id"],
                        "device_no": item["device_no_snapshot"],
                        "valid_from": item["valid_from"],
                        "valid_from_batch_id": item["valid_from_batch_id"],
                    }
                )
            output.append(
                {
                    "group_code": group["group_code"],
                    "as_of": as_of,
                    "references": sorted(
                        grouped.values(),
                        key=lambda entry: (entry["ref_type"], entry["business_ref"] or ""),
                    ),
                }
            )
    finally:
        conn.close()
    return {"ok": True, "as_of": as_of, "groups": output}


def _business_ref(conn: sqlite3.Connection, ref_type: str, ref_id: int) -> str | None:
    row = conn.execute(
        f"SELECT business_ref FROM {ref_type} WHERE id=?", (ref_id,)
    ).fetchone()
    return row["business_ref"] if row else None


def reference_history(
    path: str | os.PathLike[str], *, business_ref: str
) -> dict[str, Any]:
    conn = connect(path, readonly=True)
    try:
        ref_type = None
        ref_id = None
        for table in REF_TYPES:
            row = conn.execute(
                f"SELECT id FROM {table} WHERE business_ref=?", (business_ref,)
            ).fetchone()
            if row:
                ref_type, ref_id = table, row["id"]
                break
        if ref_type is None:
            raise ToolError(f"unknown business reference: {business_ref}")
        current = _row(
            conn.execute(
                f"SELECT * FROM {ref_type} WHERE id=?", (ref_id,)
            ).fetchone()
        )
        history = _rows(
            conn.execute(
                "SELECT * FROM reference_history WHERE ref_type=? AND ref_id=? "
                "ORDER BY valid_from, id",
                (ref_type, ref_id),
            )
        )
        for item in history:
            device = _device(conn, item["device_id"])
            item["device_no_now"] = device["device_no"] if device else None
    finally:
        conn.close()
    return {
        "ok": True,
        "business_ref": business_ref,
        "ref_type": ref_type,
        "current": current,
        "history": history,
    }


def _check(name: str, passed: bool, detail: Any) -> dict[str, Any]:
    return {"name": name, "passed": passed, "detail": detail}


def verify(path: str | os.PathLike[str]) -> dict[str, Any]:
    conn = connect(path, readonly=True)
    checks: list[dict[str, Any]] = []
    try:
        groups = _select_groups(conn, None)
        for group in groups:
            code = group["group_code"]
            group["expected_business_refs"] = list(EXPECTED_BUSINESS_REFS.get(code, ()))
            pf = preflight_group(conn, code)
            applied = _applied_request(conn, code)
            canonical_id = group["device_a_id"]
            retired_id = group["device_b_id"]
            refs = _references(conn, [canonical_id, retired_id])
            if applied:
                checks.append(
                    _check(
                        f"{code}: retired device merged",
                        (pf["retired"] or {}).get("status") == "merged"
                        and (pf["retired"] or {}).get("merged_into_id") == canonical_id,
                        pf["retired"],
                    )
                )
                checks.append(
                    _check(
                        f"{code}: no live reference on retired device",
                        all(ref["device_id"] != retired_id for ref in refs),
                        [ref["business_ref"] for ref in refs if ref["device_id"] == retired_id],
                    )
                )
                checks.append(
                    _check(
                        f"{code}: all live references on canonical device",
                        all(ref["device_id"] == canonical_id for ref in refs),
                        [
                            {
                                "business_ref": ref["business_ref"],
                                "device_id": ref["device_id"],
                            }
                            for ref in refs
                        ],
                    )
                )
            else:
                checks.append(
                    _check(
                        f"{code}: not applied leaves devices active",
                        (pf["canonical"] or {}).get("status") == "active"
                        and (pf["retired"] or {}).get("status", "active") == "active",
                        {
                            "canonical": (pf["canonical"] or {}).get("status"),
                            "retired": (pf["retired"] or {}).get("status"),
                        },
                    )
                )
                canonical_refs = [ref for ref in refs if ref["device_id"] == canonical_id]
                retired_refs = [ref for ref in refs if ref["device_id"] == retired_id]
                all_refs = canonical_refs + retired_refs
                checks.append(
                    _check(
                        f"{code}: original references still queryable",
                        all(
                            business_ref
                            in {
                                ref["business_ref"]
                                for ref in canonical_refs + retired_refs
                            }
                            for business_ref in group["expected_business_refs"]
                        )
                        and len(all_refs) == len(group["expected_business_refs"]),
                        {
                            "canonical_refs": [ref["business_ref"] for ref in canonical_refs],
                            "retired_refs": [ref["business_ref"] for ref in retired_refs],
                            "expected": group["expected_business_refs"],
                        },
                    )
                )

            if code == "A":
                acc_refs = [
                    ref for ref in refs if ref["ref_type"] == "acceptance"
                ]
                active = [ref for ref in acc_refs if ref["status"] == "active"]
                if applied:
                    checks.append(
                        _check(
                            "A: exactly one acceptance retained",
                            len(active) == 1,
                            [ref["business_ref"] for ref in active],
                        )
                    )
                    checks.append(
                        _check(
                            "A: superseded acceptance kept queryable",
                            any(ref["status"] == "superseded" for ref in acc_refs),
                            [
                                {
                                    "business_ref": ref["business_ref"],
                                    "status": ref["status"],
                                    "superseded_by": ref["superseded_by"],
                                }
                                for ref in acc_refs
                            ],
                        )
                    )
                else:
                    checks.append(
                        _check(
                            "A: conflicting pair left untouched and both queryable",
                            len(active) == 2
                            and {ref["business_ref"] for ref in active}
                            == {"ACC-A-001", "ACC-A-OLD-002"},
                            [ref["business_ref"] for ref in active],
                        )
                    )
            if code == "CP-NAME":
                checks.append(
                    _check(
                        "CP-NAME: devices stay independent",
                        not applied
                        and pf["canonical"]["id"] != pf["retired"]["id"]
                        and pf["canonical"]["status"] == "active"
                        and pf["retired"]["status"] == "active",
                        pf["findings"],
                    )
                )
            if code == "ONE-SIDED":
                checks.append(
                    _check(
                        "ONE-SIDED: mapping stays pending",
                        not applied
                        and len(pf["mappings"]) == 1
                        and not pf["mappings"][0]["target_device_no"],
                        pf["mappings"],
                    )
                )

        open_history = conn.execute(
            "SELECT ref_type, ref_id, COUNT(*) AS n FROM reference_history "
            "WHERE valid_to IS NULL GROUP BY ref_type, ref_id HAVING COUNT(*)<>1"
        ).fetchall()
        checks.append(
            _check(
                "history: one open version per reference",
                not open_history,
                _rows(open_history),
            )
        )
        mismatch = conn.execute(
            "SELECT r.ref_type, r.id, r.device_id, h.device_id AS history_device_id "
            "FROM ("
            "SELECT 'maintenance' ref_type, id, device_id FROM maintenance "
            "UNION ALL SELECT 'inspection', id, device_id FROM inspection "
            "UNION ALL SELECT 'acceptance', id, device_id FROM acceptance"
            ") r JOIN reference_history h ON h.ref_type=r.ref_type AND h.ref_id=r.id "
            "AND h.valid_to IS NULL WHERE h.device_id<>r.device_id"
        ).fetchall()
        checks.append(
            _check(
                "history: open version matches current attachment",
                not mismatch,
                _rows(mismatch),
            )
        )
        bad_refs = conn.execute(
            "SELECT id, business_ref FROM maintenance WHERE device_id IN "
            "(SELECT id FROM device WHERE status='merged') "
            "UNION ALL SELECT id, business_ref FROM inspection WHERE device_id IN "
            "(SELECT id FROM device WHERE status='merged') "
            "UNION ALL SELECT id, business_ref FROM acceptance WHERE device_id IN "
            "(SELECT id FROM device WHERE status='merged')"
        ).fetchall()
        checks.append(
            _check(
                "no reference points at a merged device",
                not bad_refs,
                _rows(bad_refs),
            )
        )
    finally:
        conn.close()
    passed = all(check["passed"] for check in checks)
    return {"ok": passed, "checks": checks}
