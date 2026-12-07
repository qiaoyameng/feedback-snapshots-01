"""Reference end-to-end narrative for GSB1109-PERSONAL-62859.

Runs the exact scenario from the task prompt against a Peewee SQLite ledger:

* Channel A (渠道甲) daily batch scope is lines 1, 2, 3.
* First arrival carries only line 1; a confirmed manual supplement reuses
  order number "3".
* Channel B (渠道乙) collects the same day in full and advances independently.
* Second A arrival brings lines 2 and 3; batch line 3 differs from the manual
  fact; a separate receipt cancels line 2 (which also has goods-receipt evidence).
* A advances only after receivable + cancellation evidence is complete; the
  manual fact for 3 and the batch-vs-manual diff are preserved; line 2 is
  adjudicated canceled and A books only the actually receivable lines.
* The cancellation/batch order is swapped and the old lists are replayed;
  release scope, confirmed supplements and effective versions stay identical.

Run directly:  .venv/bin/python order_seal_scenario.py
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from typing import Any

from peewee import SqliteDatabase

from order_seal import (
    AccountLine,
    BatchRelease,
    OrderSealLedger,
    canonical_json,
)

BATCH_DATE = "2026-12-08"
CHANNEL_A = "A"
CHANNEL_B = "B"

A_SCOPE_LINES = [1, 2, 3]
B_SCOPE_LINES = [1, 2]

A_WAVE_1_ROWS = [
    {
        "line_no": 1,
        "order_no": "1",
        "payload": {"line": "订单行1", "amount": 100, "goods": "实物到货-1"},
    }
]
A_LIST_1_ITEMS = [{"line_no": 1, "line_type": "receivable"}]

A_MANUAL_3_PAYLOAD = {
    "line": "人工确认补录-3",
    "amount": 300,
    "confirmed_by": "clerk-lin",
    "note": "人工核实事实，不得被批输入覆盖",
}

B_WAVE_ROWS = [
    {"line_no": 1, "order_no": "1", "payload": {"line": "渠道乙订单1", "amount": 10}},
    {"line_no": 2, "order_no": "2", "payload": {"line": "渠道乙订单2", "amount": 20}},
]
B_LIST_ITEMS = [
    {"line_no": 1, "line_type": "receivable"},
    {"line_no": 2, "line_type": "receivable"},
]

A_WAVE_2_ROWS = [
    {
        "line_no": 2,
        "order_no": "2",
        "payload": {
            "line": "订单行2",
            "amount": 200,
            "quantity": 2,
            "goods": "实收到货-2",
        },
    },
    {
        "line_no": 3,
        "order_no": "3",
        "payload": {
            "line": "订单行3-批输入原资料",
            "amount": 350,
            "goods": "批件-3",
            "source": "daily-batch",
        },
    },
]
A_LIST_2_ITEMS = [
    {"line_no": 2, "line_type": "cancellation"},
    {"line_no": 3, "line_type": "receivable"},
]
A_GOODS_2_PAYLOAD = {
    "line_no": 2,
    "received_quantity": 2,
    "voucher": "GOODS-A-2",
    "note": "实收到货",
}
A_CANCEL_2_PAYLOAD = {
    "line_no": 2,
    "reason": "客户取消",
    "voucher": "CANCEL-A-2",
    "cancelled_by": "channel-A",
}

SEQ = {
    "A-open": 0,
    "A-wave-1": 1,
    "A-list-1": 2,
    "A-manual-3": 3,
    "B-open": 4,
    "B-wave-all": 5,
    "B-list-all": 6,
    "A-wave-2": 7,
    "A-list-2": 8,
    "A-goods-2": 9,
    "A-cancel-2": 10,
}


@dataclass
class NarrativeRun:
    ledger: OrderSealLedger
    swap_cancel: bool
    checkpoints: dict[str, dict[str, Any]] = field(default_factory=dict)
    advances: list[dict[str, Any]] = field(default_factory=list)

    def snapshot(self) -> dict[str, Any]:
        return self.ledger.result_snapshot()


def channel_view(ledger: OrderSealLedger, channel_code: str) -> dict[str, Any]:
    accounts = [
        {
            "line_no": account.line_no,
            "status": account.status,
            "source": account.source,
            "version": account.current_version,
            "payload": json.loads(account.payload_json),
            "frozen": bool(account.frozen_release_key),
        }
        for account in AccountLine.select().where(
            (AccountLine.channel_code == channel_code)
            & (AccountLine.batch_date == BATCH_DATE)
        ).order_by(AccountLine.line_no)
    ]
    releases = [
        release.release_key
        for release in BatchRelease.select().where(
            (BatchRelease.channel_code == channel_code)
            & (BatchRelease.batch_date == BATCH_DATE)
        ).order_by(BatchRelease.batch_no)
    ]
    return {
        "visible_batch_no": ledger.visible_batch_no(channel_code, BATCH_DATE),
        "releases": releases,
        "accounts": accounts,
        "posted_lines": [
            (line["line_no"], line["source"], canonical_json(line["payload"]))
            for line in ledger.effective_receivable_lines(channel_code, BATCH_DATE)
        ],
        "completion": ledger.completion_status(channel_code, BATCH_DATE),
    }


def _checkpoint(run: NarrativeRun, name: str) -> None:
    run.checkpoints[name] = {
        "A": channel_view(run.ledger, CHANNEL_A),
        "B": channel_view(run.ledger, CHANNEL_B),
    }


def _advance(run: NarrativeRun, channel_code: str, seq_key: str) -> None:
    release = run.ledger.advance_if_complete(
        channel_code, BATCH_DATE, event_seq=SEQ[seq_key]
    )
    run.advances.append(
        {"channel": channel_code, "seq": seq_key, "release_key": release.release_key if release else None}
    )


def run_narrative(ledger: OrderSealLedger, *, swap_cancel: bool = False) -> NarrativeRun:
    """Drive the full story. ``swap_cancel`` moves A's cancellation receipt
    before the second batch wave (取消与批插先后互换)."""
    run = NarrativeRun(ledger=ledger, swap_cancel=swap_cancel)

    ledger.register_channel(CHANNEL_A, "渠道甲")
    ledger.open_daily_batch(
        CHANNEL_A, BATCH_DATE, A_SCOPE_LINES, channel_name="渠道甲"
    )

    ledger.receive_batch_wave(
        CHANNEL_A, BATCH_DATE, "A-wave-1", A_WAVE_1_ROWS, event_seq=SEQ["A-wave-1"]
    )
    ledger.receive_manifest(
        CHANNEL_A, BATCH_DATE, "A-list-1", A_LIST_1_ITEMS, event_seq=SEQ["A-list-1"]
    )
    ledger.reconcile(CHANNEL_A, BATCH_DATE, event_seq=SEQ["A-list-1"])
    _checkpoint(run, "a_wave1")

    ledger.create_single_entry(
        CHANNEL_A,
        BATCH_DATE,
        order_no="3",
        payload=A_MANUAL_3_PAYLOAD,
        entry_ref="A-manual-3",
        confirmed=True,
        operator="clerk-lin",
        event_seq=SEQ["A-manual-3"],
    )
    ledger.reconcile(CHANNEL_A, BATCH_DATE, event_seq=SEQ["A-manual-3"])
    _checkpoint(run, "a_manual3")

    ledger.register_channel(CHANNEL_B, "渠道乙")
    ledger.open_daily_batch(CHANNEL_B, BATCH_DATE, B_SCOPE_LINES, channel_name="渠道乙")
    ledger.receive_batch_wave(
        CHANNEL_B, BATCH_DATE, "B-wave-all", B_WAVE_ROWS, event_seq=SEQ["B-wave-all"]
    )
    ledger.receive_manifest(
        CHANNEL_B, BATCH_DATE, "B-list-all", B_LIST_ITEMS, event_seq=SEQ["B-list-all"]
    )
    ledger.reconcile(CHANNEL_B, BATCH_DATE, event_seq=SEQ["B-list-all"])
    _advance(run, CHANNEL_B, "B-list-all")
    _checkpoint(run, "b_complete")

    if swap_cancel:
        ledger.receive_cancellation_receipt(
            CHANNEL_A,
            BATCH_DATE,
            2,
            "A-cancel-2",
            A_CANCEL_2_PAYLOAD,
            event_seq=SEQ["A-cancel-2"],
        )
        ledger.reconcile(CHANNEL_A, BATCH_DATE, event_seq=SEQ["A-cancel-2"])
        _checkpoint(run, "a_cancel_early")

    ledger.receive_batch_wave(
        CHANNEL_A, BATCH_DATE, "A-wave-2", A_WAVE_2_ROWS, event_seq=SEQ["A-wave-2"]
    )
    ledger.receive_manifest(
        CHANNEL_A, BATCH_DATE, "A-list-2", A_LIST_2_ITEMS, event_seq=SEQ["A-list-2"]
    )
    ledger.receive_goods_receipt(
        CHANNEL_A,
        BATCH_DATE,
        2,
        "A-goods-2",
        A_GOODS_2_PAYLOAD,
        event_seq=SEQ["A-goods-2"],
    )
    ledger.reconcile(CHANNEL_A, BATCH_DATE, event_seq=SEQ["A-goods-2"])
    _advance(run, CHANNEL_A, "A-goods-2")
    _checkpoint(run, "a_second_arrival")

    if not swap_cancel:
        ledger.receive_cancellation_receipt(
            CHANNEL_A,
            BATCH_DATE,
            2,
            "A-cancel-2",
            A_CANCEL_2_PAYLOAD,
            event_seq=SEQ["A-cancel-2"],
        )
        ledger.reconcile(CHANNEL_A, BATCH_DATE, event_seq=SEQ["A-cancel-2"])
        _advance(run, CHANNEL_A, "A-cancel-2")
    else:
        _advance(run, CHANNEL_A, "A-cancel-2")
    _checkpoint(run, "a_final")

    return run


def replay_old_lists(ledger: OrderSealLedger) -> None:
    """Re-deliver the old channel lists with identical keys and payloads."""
    ledger.receive_manifest(
        CHANNEL_A, BATCH_DATE, "A-list-1", A_LIST_1_ITEMS, event_seq=SEQ["A-list-1"]
    )
    ledger.receive_manifest(
        CHANNEL_A, BATCH_DATE, "A-list-2", A_LIST_2_ITEMS, event_seq=SEQ["A-list-2"]
    )
    ledger.receive_manifest(
        CHANNEL_B, BATCH_DATE, "B-list-all", B_LIST_ITEMS, event_seq=SEQ["B-list-all"]
    )
    ledger.reconcile(CHANNEL_A, BATCH_DATE, event_seq=SEQ["A-cancel-2"])
    ledger.reconcile(CHANNEL_B, BATCH_DATE, event_seq=SEQ["B-list-all"])
    ledger.advance_if_complete(CHANNEL_A, BATCH_DATE, event_seq=SEQ["A-cancel-2"])
    ledger.advance_if_complete(CHANNEL_B, BATCH_DATE, event_seq=SEQ["B-list-all"])


def expected_canonical_facts(run: NarrativeRun) -> list[tuple[str, bool, str]]:
    """Observable acceptance facts for the canonical run."""
    ledger = run.ledger
    checks: list[tuple[str, bool, str]] = []

    a_final = run.checkpoints["a_final"]["A"]
    b_final = run.checkpoints["a_final"]["B"]
    a_after_b = run.checkpoints["b_complete"]["A"]
    b_after_b = run.checkpoints["b_complete"]["B"]
    a_pre_cancel = run.checkpoints["a_second_arrival"]["A"]

    posted_a = {line_no: source for line_no, source, _ in a_final["posted_lines"]}
    checks.append((
        "A 最终实际应入行只有行 1(批) 与行 3(人工)",
        posted_a == {1: "batch", 3: "manual"},
        f"posted={posted_a}",
    ))

    account_a = {item["line_no"]: item for item in a_final["accounts"]}
    checks.append((
        "A 行 2 判定为取消且保留账行",
        account_a.get(2, {}).get("status") == "canceled",
        f"line2={account_a.get(2)}",
    ))
    checks.append((
        "A 行 3 的有效版本是人工补录事实(amount=300)",
        account_a.get(3, {}).get("source") == "manual"
        and account_a[3]["payload"].get("amount") == A_MANUAL_3_PAYLOAD["amount"],
        f"line3={account_a.get(3)}",
    ))
    checks.append((
        "A 行 1 来自暂存批插(amount=100)",
        account_a.get(1, {}).get("source") == "batch"
        and account_a[1]["payload"].get("amount") == 100,
        f"line1={account_a.get(1)}",
    ))

    trace_3 = ledger.trace_line(CHANNEL_A, BATCH_DATE, 3)
    diffs = trace_3["discrepancies"]
    diff_fields = {diff["field"] for record in diffs for diff in record["field_diffs"]}
    checks.append((
        "A 行 3 保留人工事实与批输入的字段差异证据",
        len(diffs) == 1
        and {"amount", "line"} <= diff_fields
        and trace_3["manual_entries"][0]["confirmed"] is True
        and trace_3["staging"]["payload"]["amount"] == 350,
        f"diffs={diffs}",
    ))

    trace_2 = ledger.trace_line(CHANNEL_A, BATCH_DATE, 2)
    version_trail = [(v["version"], v["status"], v["source"]) for v in trace_2["versions"]]
    checks.append((
        "A 行 2 同时保留实收到货与取消判定(版本轨迹 posted->canceled)",
        version_trail == [(1, "posted", "batch"), (2, "canceled", "batch")]
        and len(trace_2["goods_receipts"]) == 1
        and len(trace_2["cancellation_receipts"]) == 1,
        f"trail={version_trail}",
    ))

    checks.append((
        "乙同日正常收齐并先于甲推进可见批号 1->2",
        b_after_b["visible_batch_no"] == 2 and b_after_b["releases"] == ["release:B:2026-12-08:1"],
        f"B={b_after_b['visible_batch_no']} releases={b_after_b['releases']}",
    ))
    checks.append((
        "乙收齐时甲仍停在批号 1 且无发布",
        a_after_b["visible_batch_no"] == 1 and a_after_b["releases"] == [],
        f"A={a_after_b['visible_batch_no']} releases={a_after_b['releases']}",
    ))
    pre_cancel_advance = next(
        (item for item in run.advances if item["channel"] == CHANNEL_A and item["seq"] == "A-goods-2"),
        None,
    )
    checks.append((
        "甲第二次到货(取消回单前)仍不推进批号",
        a_pre_cancel["visible_batch_no"] == 1
        and a_pre_cancel["releases"] == []
        and pre_cancel_advance is not None
        and pre_cancel_advance["release_key"] is None,
        f"pre_cancel_visible={a_pre_cancel['visible_batch_no']} pre_cancel_advance={pre_cancel_advance}",
    ))
    checks.append((
        "甲收齐应收+取消证据后推进到批号 2 并发布",
        a_final["visible_batch_no"] == 2 and a_final["releases"] == ["release:A:2026-12-08:1"],
        f"A={a_final['visible_batch_no']} releases={a_final['releases']}",
    ))
    checks.append((
        "乙最终批号保持 2(各渠道独立运行)",
        b_final["visible_batch_no"] == 2 and len(b_final["releases"]) == 1,
        f"B={b_final['visible_batch_no']}",
    ))
    return checks


def run_all_checks(database: SqliteDatabase | None = None) -> list[tuple[str, bool, str]]:
    """Execute canonical + swap + replay and return every check result."""
    own_db = database is None
    db = database or SqliteDatabase(":memory:")

    canonical_ledger = OrderSealLedger(db)
    canonical_run = run_narrative(canonical_ledger, swap_cancel=False)
    checks = expected_canonical_facts(canonical_run)
    canonical_snapshot = canonical_run.snapshot()
    canonical_counts = canonical_ledger.table_counts()

    swapped_ledger = OrderSealLedger(SqliteDatabase(":memory:"))
    swapped_run = run_narrative(swapped_ledger, swap_cancel=True)
    swapped_snapshot = swapped_run.snapshot()
    checks.append((
        "取消与批插互换后最终快照完全一致(发布范围/确认补录/版本结果)",
        swapped_snapshot == canonical_snapshot,
        "snapshot mismatch" if swapped_snapshot != canonical_snapshot else "identical",
    ))
    if swapped_snapshot != canonical_snapshot:
        for key in canonical_snapshot:
            if canonical_snapshot[key] != swapped_snapshot.get(key):
                checks.append((f"快照差异段:{key}", False, f"canonical={canonical_snapshot[key][:3]} swapped={swapped_snapshot.get(key, [])[:3]}"))

    replay_ledger = OrderSealLedger(SqliteDatabase(":memory:"))
    replay_run = run_narrative(replay_ledger, swap_cancel=False)
    replay_snapshot_before = replay_run.snapshot()
    counts_before = replay_ledger.table_counts()
    replay_old_lists(replay_ledger)
    replay_snapshot_after = replay_run.snapshot()
    counts_after = replay_ledger.table_counts()
    checks.append((
        "重放旧清单后结果快照不变",
        replay_snapshot_after == replay_snapshot_before == canonical_snapshot,
        "replay snapshot drift" if replay_snapshot_after != replay_snapshot_before else "stable",
    ))
    checks.append((
        "重放旧清单不产生重复证据/账行",
        counts_after == counts_before,
        f"before={counts_before} after={counts_after}",
    ))

    swapped_ledger.close()
    replay_ledger.close()
    if own_db:
        canonical_ledger.close()
    return checks


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    db_path = None
    if "--db" in argv:
        db_path = argv[argv.index("--db") + 1]
    database = SqliteDatabase(db_path) if db_path else None
    checks = run_all_checks(database)
    failures = 0
    for name, ok, detail in checks:
        marker = "PASS" if ok else "FAIL"
        print(f"[{marker}] {name}")
        if not ok:
            failures += 1
            print(f"        {detail}")
    print(f"\n{len(checks) - failures}/{len(checks)} scenario checks passed.")
    if db_path:
        print(f"SQLite database retained at: {db_path}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
