"""Deterministic seed data for the narrative scenario and the scale benchmark.

The demo scenario encodes every clause of the task story with exact,
hand-verifiable numbers:

* D01 望京商圈 has three pairs sharing ticket T-WJ-01 (the shared-ticket bias);
* P-WJ-03's store S-WJ-03B is the late signed result, visible only in V2 and
  only for the September window;
* D02 has two pairs sharing T-ZGC-01; D03 has one pair on T-GM-01;
* W1 (August) is complete in both versions and must be unchanged by the
  September late supplement;
* W2 under V1 excludes P-WJ-03 with an explicit reason; under V2 all six pairs
  participate and the comparison changes.
"""

from __future__ import annotations

import json
import os
import random

from .engine import analyze_window
from .storage import connect_pilot_db, init_pilot_db, insert_observation_rows, persist_analysis

DEMO_VERSIONS = [
    (
        "V-2026-09",
        "门店试点分析正式版 V1（旧批准版，迟到结果未补齐）",
        "approved",
        "2026-10-08T18:00:00",
        "2026-10-08T18:00:00",
        1,
        "按 2026-10-08 批准时的样本与抽签设计冻结，可随时重开；当时 9 月窗望京 P-WJ-03 结果尚未签署，本版主结果必须讲清其配对排除原因。",
    ),
    (
        "V-2026-10",
        "门店试点分析新版 V2（补齐迟到签署结果）",
        "official",
        "2026-10-16T18:00:00",
        "2026-10-16T18:00:00",
        0,
        "补齐 S-WJ-03B 于 2026-10-12 签署的 9 月窗结果；仅改变 W-2026-09 的有效组与比较结果，8 月窗与 V1 完全一致。",
    ),
]

DEMO_WINDOWS = [
    ("W-2026-08", "2026年8月观察窗", "2026-08-01T00:00:00", "2026-08-31T23:59:59"),
    ("W-2026-09", "2026年9月观察窗", "2026-09-01T00:00:00", "2026-09-30T23:59:59"),
]

DEMO_DISTRICTS = [
    ("D01", "望京商圈", "北京"),
    ("D02", "中关村商圈", "北京"),
    ("D03", "国贸商圈", "北京"),
]

# ticket_id, district_id, drawn_at, note, [pair_id, side_a_store, side_b_store,
#       side_a_name, side_b_name]
DEMO_TICKETS = [
    (
        "T-WJ-01",
        "D01",
        "2026-08-20T09:00:00",
        "望京商圈三对门店共用一张抽签票，换向时三对共同翻转",
        [
            ("P-WJ-01", "S-WJ-01A", "S-WJ-01B", "望京店-甲1", "望京店-乙1"),
            ("P-WJ-02", "S-WJ-02A", "S-WJ-02B", "望京店-甲2", "望京店-乙2"),
            (
                "P-WJ-03",
                "S-WJ-03A",
                "S-WJ-03B",
                "望京店-甲3",
                "望京店-乙3（9月结果迟到）",
            ),
        ],
    ),
    (
        "T-ZGC-01",
        "D02",
        "2026-08-21T10:30:00",
        "中关村商圈两对门店共用一张抽签票",
        [
            ("P-ZGC-01", "S-ZGC-01A", "S-ZGC-01B", "中关村店-甲1", "中关村店-乙1"),
            ("P-ZGC-02", "S-ZGC-02A", "S-ZGC-02B", "中关村店-甲2", "中关村店-乙2"),
        ],
    ),
    (
        "T-GM-01",
        "D03",
        "2026-08-22T11:00:00",
        "国贸商圈单对门店一张抽签票",
        [
            ("P-GM-01", "S-GM-01A", "S-GM-01B", "国贸店-甲1", "国贸店-乙1"),
        ],
    ),
]

# window_id -> store_id -> number of passed rows out of 20 observations.
DEMO_PASS_COUNTS = {
    "W-2026-08": {
        "S-WJ-01A": 15,
        "S-WJ-01B": 11,
        "S-WJ-02A": 13,
        "S-WJ-02B": 12,
        "S-WJ-03A": 16,
        "S-WJ-03B": 10,
        "S-ZGC-01A": 14,
        "S-ZGC-01B": 11,
        "S-ZGC-02A": 12,
        "S-ZGC-02B": 11,
        "S-GM-01A": 13,
        "S-GM-01B": 10,
    },
    "W-2026-09": {
        "S-WJ-01A": 18,
        "S-WJ-01B": 10,
        "S-WJ-02A": 16,
        "S-WJ-02B": 12,
        "S-WJ-03A": 14,
        "S-WJ-03B": 12,  # late signed result
        "S-ZGC-01A": 16,
        "S-ZGC-01B": 10,
        "S-ZGC-02A": 10,
        "S-ZGC-02B": 12,
        "S-GM-01A": 14,
        "S-GM-01B": 10,
    },
}

OBS_PER_STORE_WINDOW = 20

# Stores whose W-2026-09 actual execution crossed over relative to the
# original assignment (both members of these pairs swapped implemented arm).
DEMO_W2_CROSSOVER_STORES = {
    "S-WJ-02A": "control",
    "S-WJ-02B": "treatment",
    "S-ZGC-01A": "control",
    "S-ZGC-01B": "treatment",
}


def _pattern_flags(n: int, passed: int, salt: int = 1) -> list[int]:
    """Deterministic 0/1 pattern with exactly ``passed`` ones."""
    if passed <= 0:
        return [0] * n
    if passed >= n:
        return [1] * n
    rng = random.Random(1000003 * salt + n * 97 + passed)
    positions = set(rng.sample(range(n), passed))
    return [1 if index in positions else 0 for index in range(n)]


def _demo_observation_rows():
    for window_id, counts in DEMO_PASS_COUNTS.items():
        for ticket_id, district_id, _drawn, _note, pairs in DEMO_TICKETS:
            for pair_id, side_a, side_b, _na, _nb in pairs:
                for store_id in (side_a, side_b):
                    passed = counts[store_id]
                    flags = _pattern_flags(OBS_PER_STORE_WINDOW, passed, salt=hash(store_id) % 97)
                    month_day = "09" if window_id == "W-2026-09" else "08"
                    for index, flag in enumerate(flags):
                        day = (index % 28) + 1
                        hour = index % 24
                        yield (
                            window_id,
                            district_id,
                            pair_id,
                            store_id,
                            f"2026-{month_day}-{day:02d}T{hour:02d}:{(index * 7) % 60:02d}:00",
                            flag,
                        )


def seed_demo_connection(conn) -> None:
    """Insert the full narrative scenario into an open pilot connection."""
    conn.executemany(
        "INSERT INTO pilot_versions "
        "(version_id, title, status, approved_at, as_of, is_current, description) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        DEMO_VERSIONS,
    )
    conn.executemany(
        "INSERT INTO pilot_windows (window_id, label, starts_at, ends_at) "
        "VALUES (?, ?, ?, ?)",
        DEMO_WINDOWS,
    )
    conn.executemany(
        "INSERT INTO pilot_districts (district_id, name, city) VALUES (?, ?, ?)",
        DEMO_DISTRICTS,
    )

    store_rows = []
    pair_rows = []
    ticket_rows = []
    allocation_rows = []
    assignment_rows = []
    signoff_rows = []
    actual_rows = []

    for ticket_id, district_id, drawn_at, note, pairs in DEMO_TICKETS:
        ticket_rows.append((ticket_id, district_id, drawn_at, "ticket_joint_flip", note))
        pair_ids = []
        for pair_id, side_a, side_b, name_a, name_b in pairs:
            pair_ids.append(pair_id)
            store_rows.append((side_a, district_id, name_a))
            store_rows.append((side_b, district_id, name_b))
            pair_rows.append((pair_id, district_id, ticket_id, side_a, side_b, f"{name_a} / {name_b}"))
        assignment_all = {pair_id: "A" for pair_id in pair_ids}
        assignment_flip = {pair_id: "B" for pair_id in pair_ids}
        allocation_rows.append(
            (f"{ticket_id}-OBS", ticket_id, 0, 0.5, json.dumps(assignment_all, ensure_ascii=False), 1)
        )
        allocation_rows.append(
            (f"{ticket_id}-FLIP", ticket_id, 1, 0.5, json.dumps(assignment_flip, ensure_ascii=False), 0)
        )
        observed_alloc_id = f"{ticket_id}-OBS"
        for pair_id, side_a, side_b, _na, _nb in pairs:
            for version_id, *_ in DEMO_VERSIONS:
                assignment_rows.append(
                    (version_id, pair_id, side_a, "treatment", ticket_id, observed_alloc_id)
                )
                assignment_rows.append(
                    (version_id, pair_id, side_b, "control", ticket_id, observed_alloc_id)
                )

    conn.executemany(
        "INSERT INTO pilot_tickets "
        "(ticket_id, district_id, drawn_at, unit_kind, note) VALUES (?, ?, ?, ?, ?)",
        ticket_rows,
    )
    conn.executemany(
        "INSERT INTO pilot_stores (store_id, district_id, name) VALUES (?, ?, ?)",
        store_rows,
    )
    conn.executemany(
        "INSERT INTO pilot_pairs "
        "(pair_id, district_id, ticket_id, side_a_store, side_b_store, label) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        pair_rows,
    )
    conn.executemany(
        "INSERT INTO pilot_ticket_allocations "
        "(allocation_id, ticket_id, alloc_index, probability, assignment_json, is_observed) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        allocation_rows,
    )
    conn.executemany(
        "INSERT INTO pilot_original_assignments "
        "(version_id, pair_id, store_id, arm, ticket_id, allocation_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        assignment_rows,
    )

    # Signing timeline: August all signed 2026-09-05; September mostly 2026-09-28;
    # S-WJ-03B (P-WJ-03 side B) is the one late signed result on 2026-10-12.
    all_store_ids = [row[0] for row in store_rows]
    for store_id in all_store_ids:
        signoff_rows.append(
            ("W-2026-08", store_id, "2026-09-05T10:00:00", "试点数据分析员", "signed", None)
        )
        if store_id == "S-WJ-03B":
            signoff_rows.append(
                (
                    "W-2026-09",
                    store_id,
                    "2026-10-12T14:30:00",
                    "望京商圈门店经理",
                    "signed",
                    "门店结果迟到，2026-10-12 才完成签署补齐",
                )
            )
        else:
            signoff_rows.append(
                ("W-2026-09", store_id, "2026-09-28T10:00:00", "试点数据分析员", "signed", None)
            )
    conn.executemany(
        "INSERT INTO pilot_signoffs "
        "(window_id, store_id, signed_at, signer, state, note) VALUES (?, ?, ?, ?, ?, ?)",
        signoff_rows,
    )

    # Actual execution: August follows original grouping; September has two
    # fully crossed pairs (four stores swapped arms).
    for window_id in ("W-2026-08", "W-2026-09"):
        for ticket_id, _district, _drawn, _note, pairs in DEMO_TICKETS:
            for pair_id, side_a, side_b, _na, _nb in pairs:
                if window_id == "W-2026-09" and side_a in DEMO_W2_CROSSOVER_STORES:
                    arm_a = DEMO_W2_CROSSOVER_STORES[side_a]
                    arm_b = DEMO_W2_CROSSOVER_STORES[side_b]
                    actual_rows.append((window_id, pair_id, side_a, arm_a, 1, "实际执行交叉换组"))
                    actual_rows.append((window_id, pair_id, side_b, arm_b, 1, "实际执行交叉换组"))
                else:
                    actual_rows.append((window_id, pair_id, side_a, "treatment", 0, None))
                    actual_rows.append((window_id, pair_id, side_b, "control", 0, None))
    conn.executemany(
        "INSERT INTO pilot_actual_assignments "
        "(window_id, pair_id, store_id, actual_arm, crossed_over, note) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        actual_rows,
    )

    insert_observation_rows(conn, _demo_observation_rows(), batch_size=500)
    conn.commit()


def build_demo_database(path: str | os.PathLike[str], *, persist_runs: bool = True) -> str:
    """Create the narrative demo database at ``path`` and persist all runs."""
    path_str = os.fspath(path)
    init_pilot_db(path_str)
    conn = connect_pilot_db(path_str)
    try:
        seed_demo_connection(conn)
    finally:
        conn.close()

    if persist_runs:
        for version_id, *_ in DEMO_VERSIONS:
            for window_id, *_ in DEMO_WINDOWS:
                result = analyze_window(path_str, window_id, version_id)
                conn = connect_pilot_db(path_str)
                try:
                    persist_analysis(conn, result)
                finally:
                    conn.close()
    return path_str


def _perf_observation_stream(
    *,
    n_districts: int = 12,
    stores_per_district: int = 8,
    total_rows: int = 120_000,
    seed: int = 20261210,
):
    """Yield observation tuples for the scale dataset in bounded chunks."""
    rng = random.Random(seed)
    stores: list[tuple[str, str, str]] = []
    for district_index in range(1, n_districts + 1):
        district_id = f"D{district_index:02d}"
        pairs = stores_per_district // 2
        for pair_index in range(1, pairs + 1):
            pair_id = f"P{district_index:02d}-{pair_index:02d}"
            stores.append((district_id, pair_id, f"S{district_index:02d}-{pair_index:02d}A"))
            stores.append((district_id, pair_id, f"S{district_index:02d}-{pair_index:02d}B"))

    rows_per_store = total_rows // len(stores)
    remainder = total_rows % len(stores)
    emitted = 0
    for index, (district_id, pair_id, store_id) in enumerate(stores):
        count = rows_per_store + (1 if index < remainder else 0)
        target_rate = rng.uniform(0.35, 0.8)
        passed_total = int(round(count * target_rate))
        flags = _pattern_flags(count, passed_total, salt=index + 1)
        for row_index, flag in enumerate(flags):
            day = (row_index % 28) + 1
            hour = row_index % 24
            yield (
                "W-PERF",
                district_id,
                pair_id,
                store_id,
                f"2026-11-{day:02d}T{hour:02d}:00:00",
                flag,
            )
            emitted += 1
            if emitted >= total_rows:
                return


def build_perf_database(
    path: str | os.PathLike[str],
    *,
    n_rows: int = 120_000,
    n_districts: int = 12,
    stores_per_district: int = 8,
    seed: int = 20261210,
    persist_runs: bool = False,
) -> str:
    """Build a 120k-row-scale pilot database for update/benchmark checks."""
    path_str = os.fspath(path)
    init_pilot_db(path_str)
    conn = connect_pilot_db(path_str)
    try:
        with conn:
            conn.execute(
                "INSERT INTO pilot_versions "
                "(version_id, title, status, approved_at, as_of, is_current, description) "
                "VALUES ('V-PERF', '性能基准版本', 'official', '2026-12-01T12:00:00', "
                "'2026-12-01T12:00:00', 1, '12 万观测行性能与增量更新基准')"
            )
            conn.execute(
                "INSERT INTO pilot_windows (window_id, label, starts_at, ends_at) "
                "VALUES ('W-PERF', '2026年11月观察窗', '2026-11-01T00:00:00', '2026-11-30T23:59:59')"
            )
            for district_index in range(1, n_districts + 1):
                district_id = f"D{district_index:02d}"
                conn.execute(
                    "INSERT INTO pilot_districts (district_id, name, city) VALUES (?, ?, '北京')",
                    (district_id, f"基准商圈{district_index:02d}"),
                )
                ticket_id = f"T-{district_id}"
                conn.execute(
                    "INSERT INTO pilot_tickets "
                    "(ticket_id, district_id, drawn_at, unit_kind, note) VALUES (?, ?, ?, 'ticket_joint_flip', '同一商圈四对共用抽签票')",
                    (ticket_id, district_id, "2026-11-01T09:00:00"),
                )
                pair_count = stores_per_district // 2
                pair_specs = []
                pair_ids = []
                for pair_index in range(1, pair_count + 1):
                    pair_id = f"P{district_index:02d}-{pair_index:02d}"
                    side_a = f"S{district_index:02d}-{pair_index:02d}A"
                    side_b = f"S{district_index:02d}-{pair_index:02d}B"
                    pair_specs.append((pair_id, side_a, side_b))
                    pair_ids.append(pair_id)
                assignment_all = {pair_id: "A" for pair_id in pair_ids}
                assignment_flip = {pair_id: "B" for pair_id in pair_ids}
                conn.execute(
                    "INSERT INTO pilot_ticket_allocations "
                    "(allocation_id, ticket_id, alloc_index, probability, assignment_json, is_observed) "
                    "VALUES (?, ?, 0, 0.5, ?, 1)",
                    (f"{ticket_id}-OBS", ticket_id, json.dumps(assignment_all)),
                )
                conn.execute(
                    "INSERT INTO pilot_ticket_allocations "
                    "(allocation_id, ticket_id, alloc_index, probability, assignment_json, is_observed) "
                    "VALUES (?, ?, 1, 0.5, ?, 0)",
                    (f"{ticket_id}-FLIP", ticket_id, json.dumps(assignment_flip)),
                )
                for pair_id, side_a, side_b in pair_specs:
                    conn.execute(
                        "INSERT INTO pilot_stores (store_id, district_id, name) VALUES (?, ?, ?)",
                        (side_a, district_id, f"{district_id}-{pair_id}-甲"),
                    )
                    conn.execute(
                        "INSERT INTO pilot_stores (store_id, district_id, name) VALUES (?, ?, ?)",
                        (side_b, district_id, f"{district_id}-{pair_id}-乙"),
                    )
                    conn.execute(
                        "INSERT INTO pilot_pairs "
                        "(pair_id, district_id, ticket_id, side_a_store, side_b_store, label) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (pair_id, district_id, ticket_id, side_a, side_b, pair_id),
                    )
                    conn.execute(
                        "INSERT INTO pilot_original_assignments "
                        "(version_id, pair_id, store_id, arm, ticket_id, allocation_id) "
                        "VALUES ('V-PERF', ?, ?, 'treatment', ?, ?)",
                        (pair_id, side_a, ticket_id, f"{ticket_id}-OBS"),
                    )
                    conn.execute(
                        "INSERT INTO pilot_original_assignments "
                        "(version_id, pair_id, store_id, arm, ticket_id, allocation_id) "
                        "VALUES ('V-PERF', ?, ?, 'control', ?, ?)",
                        (pair_id, side_b, ticket_id, f"{ticket_id}-OBS"),
                    )
                    conn.execute(
                        "INSERT INTO pilot_actual_assignments "
                        "(window_id, pair_id, store_id, actual_arm, crossed_over) "
                        "VALUES ('W-PERF', ?, ?, 'treatment', 0)",
                        (pair_id, side_a),
                    )
                    conn.execute(
                        "INSERT INTO pilot_actual_assignments "
                        "(window_id, pair_id, store_id, actual_arm, crossed_over) "
                        "VALUES ('W-PERF', ?, ?, 'control', 0)",
                        (pair_id, side_b),
                    )
                    for store_id in (side_a, side_b):
                        conn.execute(
                            "INSERT INTO pilot_signoffs "
                            "(window_id, store_id, signed_at, signer, state) "
                            "VALUES ('W-PERF', ?, '2026-12-01T10:00:00', '基准流程', 'signed')",
                            (store_id,),
                        )

            insert_observation_rows(
                conn,
                _perf_observation_stream(
                    n_districts=n_districts,
                    stores_per_district=stores_per_district,
                    total_rows=n_rows,
                    seed=seed,
                ),
                batch_size=8000,
            )
            from .storage import refresh_store_aggregates

            refresh_store_aggregates(conn)
    finally:
        conn.close()

    if persist_runs:
        result = analyze_window(path_str, "W-PERF", "V-PERF")
        conn = connect_pilot_db(path_str)
        try:
            persist_analysis(conn, result)
        finally:
            conn.close()
    return path_str
