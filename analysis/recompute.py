#!/usr/bin/env python3
"""Independent recomputation engine for the temperature-vs-energy pairing audit.

This module is deliberately dependency-free (stdlib only) so the Pearson
coefficients can be reproduced from the original identifiers with a single
command and cross-checked against SQL aggregates and Datasette exports.

Pairing key (canonical): (device_id, batch_no, run_no)
Stratum/layer: model (机型: A / B / ...)
Validity rule for the adjudicated cut-off (签发前审核有效):
  * the row's version is approved (audit_status == 'approved') at or before
    the queried sign-off cutoff (approved_at <= cutoff);
  * the version is not revoked at the cutoff (revoked_at is null or > cutoff
    and no revocation record effective <= cutoff);
  * unsigned maintenance drafts / pending corrections are excluded.

Exception archives (never silently dropped):
  missing_counterpart : a valid side has no matching key on the other table
  revoked             : a candidate pair key exists only through revoked rows
  version_conflict    : on one side, the same key+version carries conflicting
                        values (duplicate active same-version reports)
  ambiguity_branch    : two mutually exclusive, equally authoritative
                        corrections under one sign-off caliber (reported
                        separately, never folded into the determined set)
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

# ---------------------------------------------------------------------------
# Statistics: three independently formulated Pearson implementations
# ---------------------------------------------------------------------------


def pearson_moment(xs: Sequence[float], ys: Sequence[float]) -> float:
    """Pearson r via raw moments (standard textbook formula)."""
    n = len(xs)
    if n < 2 or n != len(ys):
        raise ValueError("Pearson needs two equally long series with n >= 2")
    sx = sum(xs)
    sy = sum(ys)
    sxx = sum(x * x for x in xs)
    syy = sum(y * y for y in ys)
    sxy = sum(x * y for x, y in zip(xs, ys))
    num = n * sxy - sx * sy
    den = math.sqrt((n * sxx - sx * sx) * (n * syy - sy * sy))
    if den == 0:
        return float("nan")  # zero variance in one layer: r undefined
    return num / den


def pearson_deviation(xs: Sequence[float], ys: Sequence[float]) -> float:
    """Pearson r via centered deviations (independent code path)."""
    n = len(xs)
    mx = sum(xs) / n
    my = sum(ys) / n
    dx = [x - mx for x in xs]
    dy = [y - my for y in ys]
    cov = sum(a * b for a, b in zip(dx, dy))
    vx = sum(a * a for a in dx)
    vy = sum(b * b for b in dy)
    if vx == 0 or vy == 0:
        return float("nan")
    return cov / math.sqrt(vx * vy)


def pearson_sql(con: sqlite3.Connection, table_x: str, col_x: str,
                table_y: str, col_y: str, join_sql: str) -> float:
    """Cross-check coefficient computed inside SQLite from the joined pairs."""
    sql = f"""
    WITH p AS ({join_sql})
    SELECT COUNT(*),
           SUM({col_x}), SUM({col_y}),
           SUM({col_x}*{col_x}), SUM({col_y}*{col_y}),
           SUM({col_x}*{col_y})
    FROM p
    """
    n, sx, sy, sxx, syy, sxy = con.execute(sql).fetchone()
    if n < 2:
        return float("nan")
    num = n * sxy - sx * sy
    den = math.sqrt((n * sxx - sx * sx) * (n * syy - sy * sy))
    return num / den if den else float("nan")


def round_r(r: float, ndigits: int = 6) -> float | None:
    if r is None or (isinstance(r, float) and math.isnan(r)):
        return None
    return round(r, ndigits)


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Reading:
    """One measurement row from either side (temperature or energy)."""

    side: str                # 'temp' or 'energy'
    record_id: str           # original row number / 原编号 (recompute anchor)
    device_id: str
    model: str
    batch_no: str
    run_no: str             # 测次 (actual test run)
    display_seq: str | None  # 显示序号 (page-visible sequence; NOT a join key)
    value: float
    version: str
    audit_status: str       # approved / draft / pending / revoked
    approved_at: float | None = None
    revoked_at: float | None = None
    correction_id: str | None = None
    source: str = ""        # e.g. 'datasette:temperature.json?page=2' / export file
    page_size: int | None = None


@dataclass
class Pair:
    key: tuple[str, str, str]
    model: str
    temp: Reading
    energy: Reading
    pair_id: str           # stable recompute id built from original ids
    temp_value: float
    energy_value: float


@dataclass
class AuditResult:
    cutoff: float | None
    pairs: list[Pair] = field(default_factory=list)
    by_layer: dict[str, list[Pair]] = field(default_factory=dict)
    missing_counterpart: list[dict[str, Any]] = field(default_factory=list)
    revoked: list[dict[str, Any]] = field(default_factory=list)
    unapproved: list[dict[str, Any]] = field(default_factory=list)
    version_conflict: list[dict[str, Any]] = field(default_factory=list)
    ambiguity: list[dict[str, Any]] = field(default_factory=list)

    def statistics(self) -> dict[str, Any]:
        def block(pairs: Sequence[Pair]) -> dict[str, Any]:
            xs = [p.temp_value for p in pairs]
            ys = [p.energy_value for p in pairs]
            if len(pairs) < 2:
                r1 = float("nan")
                r2 = float("nan")
            else:
                r1 = pearson_moment(xs, ys)
                r2 = pearson_deviation(xs, ys)
            return {
                "valid_pairs": len(pairs),
                "pearson_r": round_r(r1),
                "pearson_r_deviation_check": round_r(r2),
                "match": (round_r(r1, 12) == round_r(r2, 12)),
                "pairs": [
                    {
                        "pair_id": p.pair_id,
                        "model": p.model,
                        "device_id": p.key[0],
                        "batch_no": p.key[1],
                        "run_no": p.key[2],
                        "temp_record_id": p.temp.record_id,
                        "energy_record_id": p.energy.record_id,
                        "temp_version": p.temp.version,
                        "energy_version": p.energy.version,
                        "temperature": p.temp_value,
                        "energy": p.energy_value,
                        "temp_source": p.temp.source,
                        "energy_source": p.energy.source,
                    }
                    for p in sorted(pairs, key=lambda p: (p.model, p.key))
                ],
            }

        layers = {m: block(ps) for m, ps in sorted(self.by_layer.items())}
        overall = block(self.pairs)
        return {
            "cutoff": self.cutoff,
            "overall": overall,
            "by_layer": layers,
            "exception_counts": {
                "missing_counterpart": len(self.missing_counterpart),
                "revoked": len(self.revoked),
                "unapproved": len(self.unapproved),
                "version_conflict": len(self.version_conflict),
                "ambiguity_branches": len(self.ambiguity),
            },
            "missing_counterpart": self.missing_counterpart,
            "revoked": self.revoked,
            "unapproved": self.unapproved,
            "version_conflict": self.version_conflict,
            "ambiguity": self.ambiguity,
        }


# ---------------------------------------------------------------------------
# Validity and pairing
# ---------------------------------------------------------------------------


def is_valid_at(rd: Reading, cutoff: float | None) -> bool:
    """A version is usable iff approved and effective before the cutoff and
    not revoked by the cutoff."""
    if rd.audit_status != "approved":
        return False
    if rd.approved_at is None:
        return False
    if cutoff is not None and rd.approved_at > cutoff:
        return False
    if rd.audit_status == "revoked":
        return False
    if rd.revoked_at is not None and (cutoff is None or rd.revoked_at <= cutoff):
        return False
    return True


def _index(readings: Iterable[Reading]) -> dict[tuple[str, str, str], list[Reading]]:
    idx: dict[tuple[str, str, str], list[Reading]] = {}
    for rd in readings:
        idx.setdefault((rd.device_id, rd.batch_no, rd.run_no), []).append(rd)
    return idx


def audit_pairings(temps: Sequence[Reading], energies: Sequence[Reading],
                   cutoff: float | None = None,
                   ambiguous_corrections: Sequence[dict[str, Any]] = ()) -> AuditResult:
    """Build the adjudicated paired set and archive every exclusion reason.

    `ambiguous_corrections` carries pre-identified mutually exclusive, equally
    authoritative correction branches; they are recorded separately and never
    merged into the determined set.
    """
    res = AuditResult(cutoff=cutoff, ambiguity=list(ambiguous_corrections))
    t_idx = _index(temps)
    e_idx = _index(energies)
    all_keys = sorted(set(t_idx) | set(e_idx))

    def pick_valid(idx: dict[tuple, list[Reading]], key: tuple, side: str):
        rows = idx.get(key, [])
        valid = [r for r in rows if is_valid_at(r, cutoff)]
        revoked_rows = [r for r in rows if r.audit_status == "revoked"
                        or (r.revoked_at is not None and (cutoff is None or r.revoked_at <= cutoff))]
        # Same key + same version with differing values on the same side.
        conflicts: list[dict[str, Any]] = []
        by_version: dict[str, list[Reading]] = {}
        for r in valid:
            by_version.setdefault(r.version, []).append(r)
        for ver, group in by_version.items():
            values = {round(r.value, 9) for r in group}
            ids = [r.record_id for r in group]
            if len(group) > 1 and len(values) > 1:
                conflicts.append({
                    "reason": "same_version_conflict",
                    "side": side,
                    "key": {"device_id": key[0], "batch_no": key[1], "run_no": key[2]},
                    "version": ver,
                    "record_ids": ids,
                    "values": sorted(values),
                    "sources": [r.source for r in group],
                })
        return valid, revoked_rows, conflicts

    for key in all_keys:
        t_valid, t_rev, t_conf = pick_valid(t_idx, key, "temp")
        e_valid, e_rev, e_conf = pick_valid(e_idx, key, "energy")
        res.version_conflict.extend(t_conf)
        res.version_conflict.extend(e_conf)

        for r in t_rev:
            res.revoked.append({"reason": "revoked", "side": "temp",
                                "record_id": r.record_id, "key": key,
                                "version": r.version, "source": r.source})
        for r in e_rev:
            res.revoked.append({"reason": "revoked", "side": "energy",
                                "record_id": r.record_id, "key": key,
                                "version": r.version, "source": r.source})

        for side, idx_rows in (("temp", t_idx.get(key, [])), ("energy", e_idx.get(key, []))):
            for r in idx_rows:
                if r in t_rev if side == "temp" else r in e_rev:
                    continue
                if is_valid_at(r, cutoff):
                    continue
                res.unapproved.append({
                    "reason": "not_approved_or_after_cutoff",
                    "side": side, "record_id": r.record_id, "key": key,
                    "version": r.version, "audit_status": r.audit_status,
                    "approved_at": r.approved_at, "value": r.value,
                    "source": r.source,
                })

        if not t_valid and e_valid:
            for r in e_valid:
                res.missing_counterpart.append({
                    "reason": "missing_temperature_side",
                    "energy_record_id": r.record_id, "key": key,
                    "energy_version": r.version, "energy_source": r.source,
                })
            continue
        if not e_valid and t_valid:
            for r in t_valid:
                res.missing_counterpart.append({
                    "reason": "missing_energy_side",
                    "temp_record_id": r.record_id, "key": key,
                    "temp_version": r.version, "temp_source": r.source,
                })
            continue
        if not t_valid or not e_valid:
            # Both sides absent in valid form but keys exist via non-valid rows;
            # revoked/draft reasons are already archived above.
            continue
        if t_conf or e_conf:
            # Conflict on a side blocks deterministic pairing until resolved.
            continue

        # Deterministic 1:1 selection when exactly one valid row per side.
        # If multiple valid versions exist, prefer the newest approved version
        # (max approved_at), which is the version effective at the cutoff.
        t_pick = sorted(t_valid, key=lambda r: (r.approved_at or 0, r.record_id))[-1]
        e_pick = sorted(e_valid, key=lambda r: (r.approved_at or 0, r.record_id))[-1]
        model = t_pick.model or e_pick.model
        pair = Pair(
            key=key, model=model, temp=t_pick, energy=e_pick,
            pair_id=f"{key[0]}|{key[1]}|{key[2]}",
            temp_value=float(t_pick.value), energy_value=float(e_pick.value),
        )
        res.pairs.append(pair)
        res.by_layer.setdefault(model, []).append(pair)

    return res


# ---------------------------------------------------------------------------
# The provided 小样 (verbatim from the task statement) — exact anchor data
# ---------------------------------------------------------------------------


def toy_readings() -> tuple[list[Reading], list[Reading]]:
    """The four canonical sample pairs given in the prompt.

    A 型: temperature/energy pairs (1,20),(2,21)
    B 型: temperature/energy pairs (10,2),(11,3)
    All rows are the approved, valid versions used by the adjudicated set.
    """
    common = dict(batch_no="B0", run_no="R1", audit_status="approved",
                  approved_at=1_796_000_000.0, version="v1", source="prompt-小样")
    temps = [
        Reading("temp", "A-T1", "DEV-A1", "A", **common, display_seq="1", value=1.0),
        Reading("temp", "A-T2", "DEV-A2", "A", **common, display_seq="2", value=2.0),
        Reading("temp", "B-T1", "DEV-B1", "B", **common, display_seq="1", value=10.0),
        Reading("temp", "B-T2", "DEV-B2", "B", **common, display_seq="2", value=11.0),
    ]
    energies = [
        Reading("energy", "A-E1", "DEV-A1", "A", **common, display_seq="1", value=20.0),
        Reading("energy", "A-E2", "DEV-A2", "A", **common, display_seq="2", value=21.0),
        Reading("energy", "B-E1", "DEV-B1", "B", **common, display_seq="1", value=2.0),
        Reading("energy", "B-E2", "DEV-B2", "B", **common, display_seq="2", value=3.0),
    ]
    return temps, energies


def toy_expected() -> dict[str, Any]:
    temps, energies = toy_readings()
    res = audit_pairings(temps, energies, cutoff=1_797_000_000.0)
    stats = res.statistics()
    # Exact rational check for the pooled coefficient.
    xs = [1, 2, 10, 11]
    ys = [20, 21, 2, 3]
    n = 4
    sx, sy = sum(xs), sum(ys)
    sxx, syy, sxy = sum(x * x for x in xs), sum(y * y for y in ys), sum(a * b for a, b in zip(xs, ys))
    num = n * sxy - sx * sy
    den = math.sqrt((n * sxx - sx * sx) * (n * syy - sy * sy))
    return {
        "stats": stats,
        "exact": {
            "n": n, "sum_t": sx, "sum_e": sy,
            "sum_t2": sxx, "sum_e2": syy, "sum_te": sxy,
            "numerator": num, "denominator": den,
            "r_exact": num / den,
            "r_exact_fraction_note": "-161 / sqrt(26650) = -0.986228...",
        },
    }


def selftest() -> int:
    exp = toy_expected()
    s = exp["stats"]
    failures: list[str] = []

    a = s["by_layer"]["A"]
    b = s["by_layer"]["B"]
    o = s["overall"]
    if a["valid_pairs"] != 2 or a["pearson_r"] != 1.0:
        failures.append(f"A layer expected n=2,r=1.0 got {a['valid_pairs']},{a['pearson_r']}")
    if b["valid_pairs"] != 2 or b["pearson_r"] != 1.0:
        failures.append(f"B layer expected n=2,r=1.0 got {b['valid_pairs']},{b['pearson_r']}")
    if o["valid_pairs"] != 4:
        failures.append(f"overall expected n=4 got {o['valid_pairs']}")
    r_pool = o["pearson_r"]
    r_exact = exp["exact"]["r_exact"]
    r_dev = pearson_deviation([p["temperature"] for layer in s["by_layer"].values() for p in layer["pairs"]],
                              [p["energy"] for layer in s["by_layer"].values() for p in layer["pairs"]])
    if r_pool is None or abs(r_pool - round(r_exact, 6)) > 1e-9:
        failures.append(f"pooled r mismatch: engine={r_pool} exact={r_exact}")
    if abs(r_dev - r_exact) > 1e-12:
        failures.append(f"deviation implementation cross-check failed: {r_dev} vs {r_exact}")
    if not o["match"]:
        failures.append("moment vs deviation implementations disagree")
    # Simpson sign pattern: layers positive, pooled strongly negative.
    if not (a["pearson_r"] > 0 and b["pearson_r"] > 0 and r_pool < 0):
        failures.append("Simpson sign pattern not reproduced")

    print("== 小样独立复算 (verbatim sample) ==")
    print(json.dumps(s, ensure_ascii=False, indent=2))
    print("\n== exact pooled arithmetic ==")
    print(json.dumps(exp["exact"], ensure_ascii=False, indent=2))
    if failures:
        print("\nSELFTEST FAILURES:")
        for f in failures:
            print(" -", f)
        return 1
    print("\nSELFTEST PASSED: A/B layers r=+1.000000 (n=2 each); "
          f"overall n=4 r={r_exact:.10f} (negative) — Simpson pattern reproduced.")
    return 0


# ---------------------------------------------------------------------------
# Fixture loader with semantic schema auto-mapping (for the real local DB)
# ---------------------------------------------------------------------------

COLUMN_ALIASES = {
    "record_id": ["record_id", "id", "row_id", "measurement_id", "reading_id", "编号", "原编号"],
    "device_id": ["device_id", "device", "equipment_id", "machine_id", "设备编号", "设备id", "设备"],
    "model": ["model", "model_type", "machine_model", "device_model", "机型", "型号"],
    "batch_no": ["batch_no", "batch", "lot_no", "run_batch", "批号", "运行批号", "批次"],
    "run_no": ["run_no", "run_id", "test_run", "run_index", "trial_no", "测次", "实际测次", "运行测次"],
    "display_seq": ["display_seq", "seq", "sequence_no", "display_order", "显示序号", "序号"],
    "value": ["value", "reading", "measurement_value", "temp", "temperature", "temperature_c",
              "energy", "energy_kwh", "consumption", "温度", "能耗", "温度值", "能耗值"],
    "version": ["version", "version_id", "rev", "revision", "版本", "版本号"],
    "audit_status": ["audit_status", "status", "approval_status", "review_status", "审核状态", "状态", "签批状态"],
    "approved_at": ["approved_at", "approved_time", "signed_at", "signoff_at", "签发时间", "审核通过时间", "签发"],
    "revoked_at": ["revoked_at", "revoked_time", "cancelled_at", "撤销时间", "撤销"],
    "correction_id": ["correction_id", "correction_no", "correction", "更正号", "更正编号"],
}

STATUS_MAP = {
    "approved": {"approved", "valid", "effective", "已审核", "审核有效", "有效", "已签发", "签发有效", "approved_valid"},
    "draft": {"draft", "unsigned", "pending_sign", "维修未签稿", "未签", "草稿", "待签", "pending", "待审核"},
    "revoked": {"revoked", "withdrawn", "cancelled", "canceled", "撤销", "已撤销", "作废"},
}


def _map_columns(cols: Sequence[str], pk_cols: Sequence[str] = ()) -> dict[str, str]:
    lower = {c.lower(): c for c in cols}
    mapping: dict[str, str] = {}
    for field_name, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            if alias.lower() in lower:
                mapping[field_name] = lower[alias.lower()]
                break
    # Fallback for the original-record id: the table primary key, then any
    # "*_id" column that is not the device id.
    if "record_id" not in mapping:
        if pk_cols:
            mapping["record_id"] = pk_cols[0]
        else:
            for c in cols:
                cl = c.lower()
                if cl.endswith("_id") and cl not in ("device_id",):
                    mapping["record_id"] = c
                    break
    return mapping


def _norm_status(raw: Any) -> str:
    if raw is None:
        return "draft"
    s = str(raw).strip().lower()
    for canon, names in STATUS_MAP.items():
        if s in names or any(n in s for n in names if not any(ch in n for ch in "ABC")):
            return canon
    return s


def load_db_readings(db_path: str, temp_table: str | None = None,
                     energy_table: str | None = None,
                     cutoff: float | None = None) -> tuple[list[Reading], list[Reading], dict]:
    """Load the two measurement tables from a SQLite fixture.

    Table names can be given explicitly; otherwise the loader picks the two
    tables whose mapped columns best match the temperature/energy semantics.
    Timestamps are accepted as unix seconds or ISO strings (parsed to epoch).
    """
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    tables = [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]

    def table_columns(t: str) -> tuple[list[str], list[str]]:
        info = list(con.execute(f'PRAGMA table_info("{t}")'))
        cols = [r[1] for r in info]
        pk = [r[1] for r in info if r[5] > 0]
        return cols, pk

    side_keywords = {
        "temp": ("temp", "temperature", "温度", "wen du"),
        "energy": ("energy", "consum", "kwh", "能耗", "neng hao", "power"),
    }

    def score_table(t: str, side: str) -> tuple[int, dict[str, str]]:
        cols, pk = table_columns(t)
        mp = _map_columns(cols, pk)
        score = len(mp)
        tl = t.lower()
        if any(k in tl for k in side_keywords[side]):
            score += 8  # table name is the strongest semantic signal
        val_col = (mp.get("value") or "").lower()
        if any(k in val_col for k in side_keywords[side]):
            score += 3
        # A generic 'value' column on a table whose name matches is enough.
        return score, mp

    def choose(side: str, explicit: str | None) -> tuple[str, dict[str, str]]:
        if explicit:
            cols, pk = table_columns(explicit)
            return explicit, _map_columns(cols, pk)
        ranked = sorted(
            ((score_table(t, side)[0], t, score_table(t, side)[1]) for t in tables),
            key=lambda x: (x[0], x[1].lower()), reverse=True)
        return ranked[0][1], ranked[0][2]

    temp_table, temp_map = choose("temp", temp_table)
    energy_table, energy_map = choose("energy", energy_table)

    def parse_ts(v: Any) -> float | None:
        if v is None:
            return None
        if isinstance(v, (int, float)):
            return float(v)
        s = str(v).strip()
        try:
            return float(s)
        except ValueError:
            pass
        import datetime as _dt
        for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d"):
            try:
                dt = _dt.strptime(s, fmt)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=__import__("datetime").timezone.utc)
                return dt.timestamp()
            except ValueError:
                continue
        return None

    def load_side(table: str, mp: dict[str, str], side: str) -> list[Reading]:
        cols = [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]
        select = ", ".join(f'"{c}"' for c in cols)
        rows = []
        for row in con.execute(f'SELECT {select} FROM "{table}"'):
            d = dict(row)

            def g(field: str, default: Any = None) -> Any:
                col = mp.get(field)
                return d.get(col, default) if col else default

            rows.append(Reading(
                side=side,
                record_id=str(g("record_id", f"{table}:{row['rowid'] if 'rowid' in row.keys() else len(rows)}")),
                device_id=str(g("device_id", "UNKNOWN")),
                model=str(g("model", "未知")),
                batch_no=str(g("batch_no", "UNKNOWN")),
                run_no=str(g("run_no", "UNKNOWN")),
                display_seq=(str(g("display_seq")) if g("display_seq") is not None else None),
                value=float(g("value")),
                version=str(g("version", "v1")),
                audit_status=_norm_status(g("audit_status", "approved")),
                approved_at=parse_ts(g("approved_at")),
                revoked_at=parse_ts(g("revoked_at")),
                correction_id=(str(g("correction_id")) if g("correction_id") is not None else None),
                source=f"sqlite:{db_path}::{table}",
            ))
        return rows

    temps = load_side(temp_table, temp_map, "temp")
    energies = load_side(energy_table, energy_map, "energy")
    meta = {"db_path": db_path, "tables": tables,
            "temp_table": temp_table, "energy_table": energy_table,
            "temp_map": temp_map, "energy_map": energy_map,
            "temp_rows": len(temps), "energy_rows": len(energies)}
    con.close()
    return temps, energies, meta


def write_outputs(result: AuditResult, out_dir: str, meta: dict | None = None) -> dict[str, str]:
    os.makedirs(out_dir, exist_ok=True)
    stats = result.statistics()
    if meta:
        stats["loader_meta"] = meta
    json_path = os.path.join(out_dir, "correlation_report.json")
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(stats, fh, ensure_ascii=False, indent=2)

    pairs_path = os.path.join(out_dir, "pairs_detail.csv")
    with open(pairs_path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["pair_id", "model", "device_id", "batch_no", "run_no",
                    "temp_record_id", "energy_record_id", "temp_version", "energy_version",
                    "temperature", "energy", "temp_source", "energy_source"])
        for layer in stats["by_layer"].values():
            for p in layer["pairs"]:
                w.writerow([p[k] for k in ("pair_id", "model", "device_id", "batch_no", "run_no",
                                           "temp_record_id", "energy_record_id", "temp_version",
                                           "energy_version", "temperature", "energy",
                                           "temp_source", "energy_source")])

    exc_path = os.path.join(out_dir, "exceptions.json")
    with open(exc_path, "w", encoding="utf-8") as fh:
        json.dump({k: stats[k] for k in ("missing_counterpart", "revoked", "unapproved",
                                         "version_conflict", "ambiguity")},
                  fh, ensure_ascii=False, indent=2)
    return {"json": json_path, "pairs_csv": pairs_path, "exceptions": exc_path}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Temperature/energy pairing + Pearson recompute")
    ap.add_argument("--selftest", action="store_true", help="run the verbatim 小样 self-test")
    ap.add_argument("--db", help="path to the local scenario SQLite database")
    ap.add_argument("--temp-table")
    ap.add_argument("--energy-table")
    ap.add_argument("--cutoff", type=float, help="sign-off cutoff as unix epoch seconds")
    ap.add_argument("--out", default="analysis/out/run", help="output directory")
    args = ap.parse_args(argv)

    if args.selftest or not args.db:
        return selftest()
    temps, energies, meta = load_db_readings(args.db, args.temp_table, args.energy_table, args.cutoff)
    result = audit_pairings(temps, energies, cutoff=args.cutoff)
    paths = write_outputs(result, args.out, meta)
    print(json.dumps(result.statistics(), ensure_ascii=False, indent=2)[:6000])
    print("\nWrote:", json.dumps(paths, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
