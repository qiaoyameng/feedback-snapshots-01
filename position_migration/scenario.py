"""Executable rendering of the GSB1109-PERSONAL-63112 migration narrative.

:func:`run_narrative` walks the complete scenario from the prompt in order and
records a pass/fail :class:`Check` for every invariant.  The same script backs
the demo under ``examples/`` and the acceptance test under ``t/unit/``.
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .gateway import (
    OUTCOME_CONFLICT,
    OUTCOME_DUPLICATE,
    OUTCOME_CONFIRMED,
    MigrationGateway,
)
from .messages import (
    mixed_conflict_envelope,
    modern_header_envelope,
    legacy_envelope,
    extended_envelope,
)
from .model import ExtendedAllocation, Position
from .subscriptions import (
    DELIVERY_CONFIRMED,
    KIND_COMPATIBILITY,
    KIND_UNDELIVERABLE_RECEIPT,
)

CF_ISSUE = "GSB-63112-CF-01"
B4_ISSUE = "GSB-63112-B4-02"
DUP_ISSUE = "GSB-63112-DUP-05"
DIFF_ONE = "GSB-63112-DIFF-06"
DIFF_TWO = "GSB-63112-DIFF-07"
MISMATCH_ISSUE = "GSB-63112-MM-08"
E12_ISSUE = "GSB-63112-E12-09"
B4_RECOVERY_ISSUE = "GSB-63112-B4-RC-10"
BURST_ISSUE = "GSB-63112-BURST-11"
OTHER_WAREHOUSE_ISSUE = "GSB-63112-C2-12"
OTHER_D_POSITION_ISSUE = "GSB-63112-D5-13"

CONFLICT_ISSUES = (CF_ISSUE, MISMATCH_ISSUE, BURST_ISSUE)
ALL_RECEIPT_ISSUES = (
    B4_ISSUE,
    DUP_ISSUE,
    DIFF_ONE,
    DIFF_TWO,
    MISMATCH_ISSUE,
    E12_ISSUE,
    B4_RECOVERY_ISSUE,
    OTHER_WAREHOUSE_ISSUE,
    OTHER_D_POSITION_ISSUE,
)


@dataclass
class Check:
    name: str
    passed: bool
    detail: str = ""

    def line(self) -> str:
        marker = "PASS" if self.passed else "FAIL"
        return f"[{marker}] {self.name}" + (f" -- {self.detail}" if self.detail else "")


@dataclass
class NarrativeResult:
    checks: list[Check] = field(default_factory=list)
    gateway: Optional[MigrationGateway] = None
    state_path: Optional[str] = None
    reopen_count: int = 0

    def check(self, name: str, condition: bool, detail: str = "") -> bool:
        self.checks.append(Check(name=name, passed=bool(condition), detail=detail))
        return bool(condition)

    @property
    def all_passed(self) -> bool:
        return all(check.passed for check in self.checks)

    def failed(self) -> list[Check]:
        return [check for check in self.checks if not check.passed]

    def report_text(self) -> str:
        lines = ["GSB1109-PERSONAL-63112 position-migration narrative checks:"]
        lines.extend(check.line() for check in self.checks)
        lines.append(
            f"summary: {sum(check.passed for check in self.checks)}/"
            f"{len(self.checks)} checks passed"
        )
        if self.gateway is not None:
            lines.append("")
            lines.append("final ledger report (JSON):")
            lines.append(json.dumps(self.gateway.report(), ensure_ascii=False, indent=2)[:6000])
        return "\n".join(lines)


def run_narrative(state_path: Optional[str] = None) -> NarrativeResult:
    """Execute the full scenario and return every invariant check."""
    result = NarrativeResult()
    if state_path is None:
        state_dir = Path(tempfile.mkdtemp(prefix="gsb1109-63112-"))
        state_path = str(state_dir / "migration-state.json")
    result.state_path = state_path

    gateway = MigrationGateway(state_path)
    result.gateway = gateway
    check = result.check

    # ------------------------------------------------------------------ 1
    # Same-number mixed conflict: body A/3 against signed header B/4.
    conflict_message = mixed_conflict_envelope(
        CF_ISSUE,
        body_position=("A", 3),
        header_position=("B", 4),
        message_id="MSG-CF-01",
    )
    conflict_result = gateway.receive(conflict_message)
    check(
        "冲突来件判定为待核而非正式分配",
        conflict_result.outcome == OUTCOME_CONFLICT
        and gateway.allocation_for(CF_ISSUE) is None,
        f"outcome={conflict_result.outcome}",
    )
    cf_records = gateway.conflicts(CF_ISSUE)
    cf_declaration_text = json.dumps(cf_records[0].declarations, ensure_ascii=False) if cf_records else ""
    check(
        "同号冲突两份实际声明均可查 (正文 A/3 与消息头 B/4)",
        len(cf_records) == 1
        and '"warehouse": "A"' in cf_declaration_text and '"bin": 3' in cf_declaration_text
        and '"warehouse": "B"' in cf_declaration_text and '"bin": 4' in cf_declaration_text,
        cf_declaration_text,
    )
    check(
        "冲突来件不在任一订阅产生正式分配投递",
        gateway.deliveries(issue_no=CF_ISSUE) == [],
    )

    # ------------------------------------------------------------------ 2
    # Ordinary header-only modern message B/4: new reads header, old gets body contract.
    b4_message = modern_header_envelope(B4_ISSUE, "B", 4, message_id="MSG-B4-02")
    b4_result = gateway.receive(b4_message)
    check(
        "只有新版合法头的普通来件确认 B/4",
        b4_result.outcome == OUTCOME_CONFIRMED
        and isinstance(b4_result.canonical, Position)
        and str(b4_result.canonical) == "B/4"
        and gateway.allocation_for(B4_ISSUE) == {"kind": "position", "warehouse": "B", "bin": 4},
    )
    b4_new_delivery = gateway.new.for_issue(B4_ISSUE)[0]
    b4_old_delivery = gateway.old.for_issue(B4_ISSUE)[0]
    check(
        "新出口从消息头读到 B/4",
        b4_new_delivery.outgoing["headers"]["warehouse"] == "B"
        and b4_new_delivery.outgoing["headers"]["bin"] == 4
        and b4_new_delivery.kind == "allocation",
    )
    check(
        "旧出口兼容来件仍带 body warehouse=B bin=4 原正文契约",
        b4_old_delivery.kind == KIND_COMPATIBILITY
        and b4_old_delivery.outgoing["body"]["warehouse"] == "B"
        and b4_old_delivery.outgoing["body"]["bin"] == 4,
    )
    check(
        "兼容投影不修改原信封 (原头仍在、原正文无仓位字段)",
        b4_old_delivery.original_envelope["headers"]["warehouse"] == "B"
        and b4_old_delivery.original_envelope["headers"]["bin"] == 4
        and "warehouse" not in b4_old_delivery.original_envelope.get("body", {}),
    )
    gateway.receive_and_confirm("old")
    gateway.receive_and_confirm("new")
    check(
        "早期普通 B/4 可在两代订阅实际签收",
        any(d.issue_no == B4_ISSUE and d.is_signed for d in gateway.old.signed_messages())
        and any(d.issue_no == B4_ISSUE and d.is_signed for d in gateway.new.signed_messages()),
    )

    # ------------------------------------------------------------------ 3
    # Same signing issue re-arrives in the other generation with equal position.
    dup_first = legacy_envelope(DUP_ISSUE, "C", 7, message_id="MSG-DUP-05A")
    dup_first_result = gateway.receive(dup_first)
    check("同号两代格式首件确认 C/7", dup_first_result.outcome == OUTCOME_CONFIRMED)
    dup_second = modern_header_envelope(DUP_ISSUE, "C", 7, message_id="MSG-DUP-05B")
    dup_second_result = gateway.receive(dup_second)
    check(
        "同签发号两代再来且仓位等价判定为同一次交付",
        dup_second_result.outcome == OUTCOME_DUPLICATE
        and dup_second_result.receipt is dup_first_result.receipt
        and len(gateway.receipts(DUP_ISSUE)) == 1
        and gateway.receipt_for_issue(DUP_ISSUE).duplicate_message_ids == ["MSG-DUP-05B"],
    )
    check(
        "等价重复不产生第二次投递",
        len(gateway.deliveries(issue_no=DUP_ISSUE)) == 2,
    )

    # ------------------------------------------------------------------ 4
    # Different issue numbers with the same position are delivered separately.
    gateway.receive(legacy_envelope(DIFF_ONE, "B", 4, message_id="MSG-DIFF-06"))
    gateway.receive(legacy_envelope(DIFF_TWO, "B", 4, message_id="MSG-DIFF-07"))
    check(
        "不同签发号即使仓位相同仍各自有入仓回单与双订阅投递",
        len(gateway.receipts(DIFF_ONE)) == 1
        and len(gateway.receipts(DIFF_TWO)) == 1
        and len(gateway.deliveries(issue_no=DIFF_ONE)) == 2
        and len(gateway.deliveries(issue_no=DIFF_TWO)) == 2,
    )

    # ------------------------------------------------------------------ 5
    # Same issue number with different positions: keep confirmed original.
    mismatch_first = gateway.receive(legacy_envelope(MISMATCH_ISSUE, "A", 3, message_id="MSG-MM-08A"))
    mismatch_second = gateway.receive(modern_header_envelope(MISMATCH_ISSUE, "B", 4, message_id="MSG-MM-08B"))
    check(
        "同号实际仓位不同时保留已确认原件 A/3",
        mismatch_first.outcome == OUTCOME_CONFIRMED
        and gateway.allocation_for(MISMATCH_ISSUE) == {"kind": "position", "warehouse": "A", "bin": 3},
    )
    mm_records = gateway.conflicts(MISMATCH_ISSUE)
    check(
        "后件 B/4 留冲突待核并记录双方",
        mismatch_second.outcome == OUTCOME_CONFLICT
        and len(mm_records) == 1
        and mm_records[0].reason == "same_issue_position_mismatch"
        and mm_records[0].kept_allocation == {"kind": "position", "warehouse": "A", "bin": 3}
        and mm_records[0].later_message_id == "MSG-MM-08B"
        and any(item["declaration"]["warehouse"] == "B" for item in mm_records[0].declarations),
    )
    check(
        "同号异仓后件不产生正式投递",
        len(gateway.deliveries(issue_no=MISMATCH_ISSUE)) == 2,
    )

    # Drain and sign every delivery accumulated so far on both subscriptions.
    gateway.receive_and_confirm("old")
    gateway.receive_and_confirm("new")

    # ------------------------------------------------------------------ 6
    # Restart: conflict receipts and all earlier state remain queryable.
    gateway = MigrationGateway.reopen(state_path)
    result.gateway = gateway
    result.reopen_count += 1
    check(
        "重启后同号冲突回执继续可查",
        len(gateway.conflicts(CF_ISSUE)) == 1
        and len(gateway.conflicts(MISMATCH_ISSUE)) == 1
        and gateway.allocation_for(MISMATCH_ISSUE)["warehouse"] == "A"
        and len(gateway.receipts()) == 5
        and len(gateway.old.signed_messages()) == 5
        and len(gateway.new.signed_messages()) == 5,
        f"receipts={len(gateway.receipts())} old_signed={len(gateway.old.signed_messages())}",
    )

    # ------------------------------------------------------------------ 7
    # E-12 revision 2 extended allocation: formal new outgoing; old gets receipt only.
    gateway.disconnect("old")
    e12_message = extended_envelope(
        E12_ISSUE,
        approval_no="E-12",
        version=2,
        segments=(("B", 4, 6), ("D", 2, 3)),
        carrier="headers",
        message_id="MSG-E12-09",
    )
    e12_result = gateway.receive(e12_message)
    canonical_e12 = e12_result.canonical
    check(
        "E-12 第 2 版为正式扩展出件且两段范围版次齐全",
        e12_result.outcome == OUTCOME_CONFIRMED
        and isinstance(canonical_e12, ExtendedAllocation)
        and canonical_e12.approval_no == "E-12"
        and canonical_e12.version == 2
        and [segment.identity() for segment in canonical_e12.segments] == [
            ("B", 4, 6), ("D", 2, 3)
        ]
        and str(canonical_e12) != "B/4",
        str(canonical_e12),
    )
    e12_new = gateway.new.for_issue(E12_ISSUE)
    e12_old = gateway.old.for_issue(E12_ISSUE)
    check(
        "新订阅收到完整 E-12 头格式 (批准号/版次/两段)",
        len(e12_new) == 1
        and e12_new[0].kind == "allocation"
        and e12_new[0].outgoing["headers"]["approval_no"] == "E-12"
        and e12_new[0].outgoing["headers"]["version"] == 2
        and [(s["warehouse"], s["bin_start"], s["bin_end"]) for s in
             e12_new[0].outgoing["headers"]["position_segments"]] == [("B", 4, 6), ("D", 2, 3)],
    )
    check(
        "旧订阅仅收到 E-12 不可交付回执和原件编号",
        len(e12_old) == 1
        and e12_old[0].kind == KIND_UNDELIVERABLE_RECEIPT
        and e12_old[0].outgoing["receipt_type"] == "undeliverable"
        and e12_old[0].outgoing["original_message_id"] == "MSG-E12-09"
        and e12_old[0].outgoing["approval_no"] == "E-12"
        and e12_old[0].status == "queued",
    )

    # New subscription actually confirms E-12 v2 while the old link is down.
    new_e12_delivered = gateway.receive_pending("new")
    gateway.confirm("new", e12_new[0].delivery_id)
    check(
        "新订阅已实际确认 E-12 第 2 版",
        any(d.issue_no == E12_ISSUE and d.is_signed for d in gateway.new.signed_messages())
        and all(d.issue_no != E12_ISSUE or d.status == DELIVERY_CONFIRMED for d in new_e12_delivered),
    )
    check(
        "断线期间旧订阅的 E-12 回执尚未送达/签收",
        any(d.issue_no == E12_ISSUE and d.status == "queued" for d in gateway.old.deliveries)
        and not any(d.issue_no == E12_ISSUE and d.is_signed for d in gateway.old.signed_messages()),
    )

    # ------------------------------------------------------------------ 8
    # A normal header-only B/4 arrives while the old subscription is still down.
    b4_recovery = gateway.receive(modern_header_envelope(
        B4_RECOVERY_ISSUE, "B", 4, message_id="MSG-B4-RC-10"))
    gateway.receive_and_confirm("new")
    check(
        "断线期间普通 B/4 照常入新出口并被确认",
        b4_recovery.outcome == OUTCOME_CONFIRMED
        and any(d.issue_no == B4_RECOVERY_ISSUE and d.is_signed for d in gateway.new.signed_messages())
        and gateway.old.for_issue(B4_RECOVERY_ISSUE)[0].kind == KIND_COMPATIBILITY
        and gateway.old.for_issue(B4_RECOVERY_ISSUE)[0].status == "queued",
    )

    # ------------------------------------------------------------------ 9
    # Another restart preserves the half-recovered subscription state.
    gateway = MigrationGateway.reopen(state_path)
    result.gateway = gateway
    result.reopen_count += 1
    check(
        "再次重启后旧订阅仍为断线且两条待达记录保留",
        gateway.old.connected is False
        and {d.issue_no for d in gateway.old.queued()} == {E12_ISSUE, B4_RECOVERY_ISSUE}
        and any(d.issue_no == E12_ISSUE and d.is_signed for d in gateway.new.signed_messages()),
    )

    gateway.connect("old")
    recovered = gateway.receive_pending("old")
    check(
        "恢复后旧订阅按序收到 E-12 不可交付回执与正常 B/4 兼容来件",
        [d.issue_no for d in recovered] == [E12_ISSUE, B4_RECOVERY_ISSUE]
        and recovered[0].kind == KIND_UNDELIVERABLE_RECEIPT
        and recovered[1].kind == KIND_COMPATIBILITY
        and recovered[1].outgoing["body"] == {"warehouse": "B", "bin": 4},
        str([(d.issue_no, d.kind) for d in recovered]),
    )
    for delivery in recovered:
        gateway.confirm("old", delivery.delivery_id)
    check(
        "旧订阅恢复后签收回执与 B/4，且保留各自原信封和签发号",
        {d.issue_no for d in gateway.old.signed_messages() if d.issue_no in {E12_ISSUE, B4_RECOVERY_ISSUE}}
        == {E12_ISSUE, B4_RECOVERY_ISSUE}
        and all(d.original_envelope.get("issue_no") == d.issue_no
                for d in gateway.old.signed_messages() if d.issue_no in {E12_ISSUE, B4_RECOVERY_ISSUE}),
    )

    # ------------------------------------------------------------------ 10
    # Equivalent E-12 re-arrival in the other generation must not re-warehouse.
    e12_duplicate = gateway.receive(extended_envelope(
        E12_ISSUE,
        approval_no="E-12",
        version=2,
        segments=(("B", 4, 6), ("D", 2, 3)),
        carrier="body",
        message_id="MSG-E12-09-DUP",
    ))
    check(
        "E-12 以两代格式再来且等价时不产生第二次入仓/投递",
        e12_duplicate.outcome == OUTCOME_DUPLICATE
        and len(gateway.receipts(E12_ISSUE)) == 1
        and len(gateway.new.for_issue(E12_ISSUE)) == 1
        and sum(1 for d in gateway.new.signed_messages() if d.issue_no == E12_ISSUE) == 1,
    )

    # ------------------------------------------------------------------ 11
    # Concentrated same-number conflicts plus a normal other-warehouse message.
    for index, (body_pos, head_pos) in enumerate(
        [(("A", 1), ("B", 1)), (("A", 2), ("B", 2)), (("A", 3), ("B", 3))], start=1
    ):
        burst_result = gateway.receive(mixed_conflict_envelope(
            BURST_ISSUE,
            body_position=body_pos,
            header_position=head_pos,
            message_id=f"MSG-BURST-{index:02d}",
        ))
        check(f"冲突集中到达第 {index} 件留待核", burst_result.outcome == OUTCOME_CONFLICT)
    c2_result = gateway.receive(legacy_envelope(OTHER_WAREHOUSE_ISSUE, "C", 2, message_id="MSG-C2-12"))
    d5_result = gateway.receive(modern_header_envelope(OTHER_D_POSITION_ISSUE, "D", 5, message_id="MSG-D5-13"))
    gateway.receive_and_confirm("old")
    gateway.receive_and_confirm("new")
    check(
        "另一家仓 C/2 正常消息在两代订阅均可确认",
        c2_result.outcome == OUTCOME_CONFIRMED
        and any(d.issue_no == OTHER_WAREHOUSE_ISSUE and d.is_signed and d.kind == "allocation"
                for d in gateway.old.signed_messages())
        and any(d.issue_no == OTHER_WAREHOUSE_ISSUE and d.is_signed
                and d.outgoing["headers"]["warehouse"] == "C"
                for d in gateway.new.signed_messages()),
    )
    check(
        "D/5 普通来件同样在两代订阅确认 (独立于 E-12 范围)",
        d5_result.outcome == OUTCOME_CONFIRMED
        and any(d.issue_no == OTHER_D_POSITION_ISSUE and d.is_signed
                and d.outgoing["body"]["warehouse"] == "D" for d in gateway.old.signed_messages())
        and any(d.issue_no == OTHER_D_POSITION_ISSUE and d.is_signed
                and d.outgoing["headers"]["bin"] == 5 for d in gateway.new.signed_messages()),
    )
    pure_conflict_issues = (CF_ISSUE, BURST_ISSUE)
    mm_deliveries = gateway.deliveries(issue_no=MISMATCH_ISSUE)
    check(
        "同号异仓后件 B/4 未投递，仅已确认原件 A/3 在两代订阅留痕",
        len(mm_deliveries) == 2
        and all(delivery.allocation == {"kind": "position", "warehouse": "A", "bin": 3}
                for delivery in mm_deliveries)
        and all(delivery.is_signed for delivery in mm_deliveries),
    )
    check(
        "集中待核冲突在任一订阅都不出现为正式分配",
        all(gateway.deliveries(issue_no=issue_no) == [] for issue_no in pure_conflict_issues)
        and not any(
            delivery.issue_no in pure_conflict_issues and delivery.is_formal_allocation
            for subscription in gateway.subscriptions.values()
            for delivery in subscription.deliveries
        )
        and len(gateway.pending_conflicts()) == 5,
        f"pending={len(gateway.pending_conflicts())}",
    )

    # ------------------------------------------------------------------ 12
    # Final queryability and global invariants.
    report = gateway.report()
    json.dumps(report, ensure_ascii=False)
    check(
        "全量报告可 JSON 序列化且含两个订阅/回单/冲突/已确认位置",
        set(report["subscriptions"]) == {"old", "new"}
        and len(report["receipts"]) == len(ALL_RECEIPT_ISSUES) == 9
        and len(report["conflicts"]) == 5
        and set(report["confirmed_allocations"]) == set(ALL_RECEIPT_ISSUES),
        f"receipts={len(report['receipts'])} conflicts={len(report['conflicts'])}",
    )
    check(
        "两个订阅各实际签收 9 条记录且每条带原信封与签发号",
        len(gateway.old.signed_messages()) == 9
        and len(gateway.new.signed_messages()) == 9
        and all(
            delivery.original_envelope.get("issue_no") == delivery.issue_no
            and delivery.issue_no
            and delivery.message_id
            for delivery in gateway.old.signed_messages() + gateway.new.signed_messages()
        ),
        f"old={len(gateway.old.signed_messages())} new={len(gateway.new.signed_messages())}",
    )
    check(
        "每个正式签发号恰好一张入仓回单",
        all(len(gateway.receipts(issue_no)) == 1 for issue_no in ALL_RECEIPT_ISSUES)
        and len(gateway.receipts()) == 9,
    )
    check(
        "已确认与待确认位置均可查询",
        gateway.confirmed_positions()[E12_ISSUE]["segments"][1]
        == {"warehouse": "D", "bin_start": 2, "bin_end": 3, "bins": [2, 3]}
        and {c.issue_no for c in gateway.pending_conflicts()} >= set(CONFLICT_ISSUES),
    )

    return result
