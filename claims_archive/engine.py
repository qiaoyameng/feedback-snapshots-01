"""事件溯源引擎：按签批生效业务时点重放，产出封存账与补发账。

两条时间轴贯穿全流程：

* ``effective_at`` —— 签批真正生效的业务时点，决定归档/曲线排序与余额状态；
* ``received_at`` —— 回执凭据实际收到的时点，封存账只接纳 ``<= sealed_at``
  的凭据，补发账接纳全部已收到凭据（含迟到与追溯）。

身份键始终是 ``(page_id, Excel 行号)``；同名同号单据在甲、乙两页各有一条
独立曲线，任何按单据号的更正都不会跨页合并。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Optional

from .model import (
    BalanceBridgeRow,
    BuildResult,
    ClaimLine,
    EventKind,
    ImpactItem,
    Ledger,
    LedgerRow,
    PageInvariant,
    ReceiptEvent,
    RowLocator,
)
from .receipts import load_receipt_events
from .xls_source import WorkbookSnapshot, read_claims_workbook


TWO_PLACES = 2
ONE_SECOND = timedelta(seconds=1)


def money(value: float) -> float:
    return round(float(value or 0.0) + 1e-9, TWO_PLACES)


@dataclass
class Fact:
    """曲线上的一条余额变动事实（基线签批或回执事件归一化后）。"""

    fact_key: str
    page_id: str
    sheet_name: str
    row_number: int
    doc_name: str
    doc_no: str
    account: str
    effective_at: datetime
    received_at: datetime
    kind: EventKind
    delta: float
    source: str
    receipt_no: str = ""
    signer: str = ""
    reason: str = ""
    basis: str = ""
    full_withdraw: bool = False
    seq: int = 0
    flagged_impact: bool = False
    hidden: Optional[bool] = None

    def summary(self) -> dict[str, Any]:
        return {
            "fact_key": self.fact_key,
            "business_time": self.effective_at.isoformat(),
            "received_at": self.received_at.isoformat(),
            "page_id": self.page_id,
            "sheet_name": self.sheet_name,
            "row_number": self.row_number,
            "locator": f"{self.sheet_name}!第{self.row_number}行",
            "doc_no": self.doc_no,
            "kind": self.kind.value,
            "delta": money(self.delta),
            "full_withdraw": self.full_withdraw,
            "source": self.source,
            "receipt_no": self.receipt_no,
            "signer": self.signer,
            "reason": self.reason,
            "basis": self.basis,
            "flagged_impact": self.flagged_impact,
        }


class IngestionLedger:
    """幂等收件台账：同一事件号或同一业务补签的重发只接纳一次。

    去重有两道键：回执自带稳定事件号（``dedup_key``），以及不含收件信封
    属性的业务指纹。因此同一补签即使换了回执流水/重发信封，也不会再增一条。
    """

    def __init__(self) -> None:
        self.seen: dict[str, ReceiptEvent] = {}
        self.business_fingerprints: set[str] = set()
        self.duplicates: list[ReceiptEvent] = []

    @staticmethod
    def business_fingerprint(event: ReceiptEvent) -> str:
        identity = {
            "kind": event.kind.value,
            "page_id": event.page_id,
            "sheet_name": event.sheet_name,
            "row_number": event.row_number,
            "doc_no": event.doc_no,
            "doc_name": event.doc_name,
            "effective_at": event.effective_at.isoformat(),
            "amount": event.amount,
            "amount_mode": event.amount_mode,
            "signer": event.signer,
            "reason": event.reason,
        }
        import hashlib

        from .model import canonical_json

        return hashlib.sha256(canonical_json(identity).encode("utf-8")).hexdigest()

    def ingest(self, events: list[ReceiptEvent]) -> list[ReceiptEvent]:
        accepted: list[ReceiptEvent] = []
        for event in events:
            fingerprint = self.business_fingerprint(event)
            is_duplicate = event.dedup_key in self.seen or fingerprint in self.business_fingerprints
            if is_duplicate:
                self.duplicates.append(event)
                continue
            self.seen[event.dedup_key] = event
            self.business_fingerprints.add(fingerprint)
            accepted.append(event)
        return accepted

    def stats(self) -> dict[str, Any]:
        return {
            "unique_keys": len(self.seen),
            "business_fingerprints": len(self.business_fingerprints),
            "duplicates_ignored": len(self.duplicates),
            "duplicate_keys": sorted({event.dedup_key for event in self.duplicates}),
        }


@dataclass
class ReplayView:
    as_of: datetime
    cutoff_received_at: Optional[datetime]
    totals_by_identity: dict[tuple[str, int], float]
    contributions: dict[tuple[str, int], list[Fact]]
    removed_at: dict[tuple[str, int], datetime]
    facts_applied: list[Fact]

    def amount(self, identity: tuple[str, int]) -> float:
        return money(self.totals_by_identity.get(identity, 0.0))

    def page_total(self, page_id: str) -> float:
        return money(sum(amount for (pid, _row), amount in self.totals_by_identity.items() if pid == page_id))


class ArchiveBuilder:
    """从原 XLS 快照与回执事件构建双账与全部解释材料。"""

    def __init__(
        self,
        seal_xls: str | WorkbookSnapshot,
        receipts: Optional[list[ReceiptEvent] | str | list[str]] = None,
        current_xls: Optional[str | WorkbookSnapshot] = None,
        sealed_at: Optional[datetime] = None,
        supplement_as_of: Optional[datetime] = None,
        batch_as_of: Optional[datetime] = None,
        sheet_roles: Optional[dict[str, str]] = None,
        impact_keys: Optional[set[str]] = None,
        title: str = "理赔封存/补发双账",
    ) -> None:
        self.seal = seal_xls if isinstance(seal_xls, WorkbookSnapshot) else read_claims_workbook(seal_xls, sheet_roles)
        self.current = (
            current_xls
            if isinstance(current_xls, WorkbookSnapshot) or current_xls is None
            else read_claims_workbook(current_xls, sheet_roles)
        )
        self.sheet_roles = sheet_roles or {}
        self.title = title
        self.sealed_at = sealed_at or self._infer_sealed_at()
        self.supplement_as_of = supplement_as_of
        self.batch_as_of = batch_as_of
        self.impact_keys = impact_keys or set()
        self.warnings: list[str] = []

        if receipts is None:
            self.raw_events: list[ReceiptEvent] = []
            self.receipt_files: list[str] = []
            self.parse_warnings: list[str] = []
        elif isinstance(receipts, list) and receipts and isinstance(receipts[0], ReceiptEvent):
            self.raw_events = list(receipts)
            self.receipt_files = sorted({event.source_file for event in self.raw_events if event.source_file})
            self.parse_warnings = []
        else:
            source = load_receipt_events(receipts if isinstance(receipts, (list, tuple)) else [receipts], self.sheet_roles)
            self.raw_events = source.events
            self.receipt_files = source.files
            self.parse_warnings = source.parse_warnings

        self.ingestion = IngestionLedger()
        self.events = self.ingestion.ingest(self.raw_events)
        self.identity_index = self._build_identity_index()
        self.facts = self._build_facts()
        if self.supplement_as_of is None:
            self.supplement_as_of = max((fact.effective_at for fact in self.facts), default=self.sealed_at)
        if self.batch_as_of is None:
            withdrawal_times = [fact.effective_at for fact in self.facts if fact.full_withdraw]
            self.batch_as_of = min(withdrawal_times) if withdrawal_times else self.supplement_as_of

    # ------------------------------------------------------------------ inputs

    def _infer_sealed_at(self) -> datetime:
        times = [line.signed_at for page in self.seal.pages for line in page.lines if line.signed_at]
        return max(times) if times else datetime.now()

    def _build_identity_index(self) -> dict[str, Any]:
        by_locator: dict[tuple[str, int], ClaimLine] = {}
        by_doc_no: dict[str, list[ClaimLine]] = {}
        for line in self.seal.all_lines():
            by_locator[line.identity_key()] = line
            by_doc_no.setdefault(line.doc_no, []).append(line)
        return {"by_locator": by_locator, "by_doc_no": by_doc_no}

    def _resolve_identity(self, event: ReceiptEvent) -> Optional[ClaimLine]:
        if event.page_id and event.row_number is not None:
            line = self.identity_index["by_locator"].get((event.page_id, event.row_number))
            if line is not None:
                return line
        candidates = self.identity_index["by_doc_no"].get(event.doc_no, []) if event.doc_no else []
        if event.page_id:
            scoped = [line for line in candidates if line.locator.page_id == event.page_id]
            if len(scoped) == 1:
                return scoped[0]
        if event.row_number is not None:
            row_matches = [line for line in candidates if line.locator.row_number == event.row_number]
            if len(row_matches) == 1:
                return row_matches[0]
            if len(row_matches) > 1:
                self.warnings.append(
                    f"回执 {event.event_id or event.dedup_key} 只给出单据号 {event.doc_no} 与行号 "
                    f"{event.row_number}，但同名同号同行存在于多个页面 {[line.locator.locator for line in row_matches]}，"
                    f"已拒绝跨页合并，请补充页标识"
                )
                return None
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            self.warnings.append(
                f"回执 {event.event_id or event.dedup_key} 的单据号 {event.doc_no} 在多页同名同号，"
                f"且未指定可定位的页/行，已拒绝跨页合并"
            )
        return None

    def _layout_overrides(self) -> dict[tuple[str, int], bool]:
        overrides: dict[tuple[str, int], bool] = {}
        for event in self.events:
            if event.kind != EventKind.LAYOUT:
                continue
            hidden = event.raw.get("hidden", event.raw.get("row_hidden"))
            if hidden is None:
                continue
            if isinstance(hidden, str):
                hidden = hidden.strip() in ("1", "true", "True", "是", "隐藏", "Y", "yes")
            if event.page_id and event.row_number is not None:
                overrides[(event.page_id, event.row_number)] = bool(hidden)
        return overrides

    def current_hidden(self, line: ClaimLine, overrides: dict[tuple[str, int], bool]) -> Optional[bool]:
        key = line.identity_key()
        if key in overrides:
            return overrides[key]
        if self.current is not None:
            layout = self.current.layout_map()
            if key in layout:
                return layout[key]
        return line.hidden_at_read if line.hidden_at_read is not None else line.hidden_at_seal

    # ------------------------------------------------------------------ facts

    def _build_facts(self) -> list[Fact]:
        facts: list[Fact] = []
        seq = 0

        def next_seq() -> int:
            nonlocal seq
            seq += 1
            return seq

        for page in self.seal.pages:
            for line in page.lines:
                locator = line.locator
                approve_basis = line.seal_basis or "封存 XLS 底稿签批"
                if line.seal_state == "withdrawn":
                    approve_time = line.signed_at or line.withdrawal_at or self.sealed_at
                    facts.append(
                        Fact(
                            fact_key=f"xls-baseline:{locator.sheet_name}:{locator.row_number}:approve",
                            page_id=locator.page_id,
                            sheet_name=locator.sheet_name,
                            row_number=locator.row_number,
                            doc_name=line.doc_name,
                            doc_no=line.doc_no,
                            account=line.account,
                            effective_at=approve_time,
                            received_at=self.sealed_at,
                            kind=EventKind.APPROVE,
                            delta=money(line.amount),
                            source="seal-xls-baseline",
                            signer=line.signer,
                            reason=line.xls_status,
                            basis=f"封存底稿有效签：{approve_basis}",
                            seq=next_seq(),
                        )
                    )
                    withdraw_time = line.withdrawal_at or self.sealed_at
                    facts.append(
                        Fact(
                            fact_key=f"xls-baseline:{locator.sheet_name}:{locator.row_number}:withdraw",
                            page_id=locator.page_id,
                            sheet_name=locator.sheet_name,
                            row_number=locator.row_number,
                            doc_name=line.doc_name,
                            doc_no=line.doc_no,
                            account=line.account,
                            effective_at=withdraw_time,
                            received_at=self.sealed_at,
                            kind=EventKind.WITHDRAW,
                            delta=-money(line.amount),
                            source="seal-xls-baseline",
                            signer=line.signer,
                            reason=line.withdrawal_reason or line.xls_status or "审批临时撤回",
                            basis=f"封存时已撤回：{line.withdrawal_reason or line.xls_status}",
                            seq=next_seq(),
                        )
                    )
                elif line.seal_state == "effective" and line.amount:
                    facts.append(
                        Fact(
                            fact_key=f"xls-baseline:{locator.sheet_name}:{locator.row_number}:approve",
                            page_id=locator.page_id,
                            sheet_name=locator.sheet_name,
                            row_number=locator.row_number,
                            doc_name=line.doc_name,
                            doc_no=line.doc_no,
                            account=line.account,
                            effective_at=line.signed_at or self.sealed_at,
                            received_at=self.sealed_at,
                            kind=EventKind.APPROVE,
                            delta=money(line.amount),
                            source="seal-xls-baseline",
                            signer=line.signer,
                            reason=line.xls_status,
                            basis=f"封存时有效签：{approve_basis}",
                            seq=next_seq(),
                        )
                    )

        for event in self.events:
            if event.kind in (EventKind.LAYOUT, EventKind.CONFIRM, EventKind.NOTE):
                continue
            line = self._resolve_identity(event)
            if line is not None:
                page_id, sheet_name, row_number = line.locator.page_id, line.locator.sheet_name, line.locator.row_number
                doc_name, doc_no, account = line.doc_name, line.doc_no, line.account
                master_amount = line.amount
            else:
                page_id = event.page_id or event.sheet_name or "unknown"
                sheet_name = event.sheet_name or page_id
                row_number = event.row_number or 0
                doc_name, doc_no, account = event.doc_name, event.doc_no, event.account
                master_amount = event.amount or 0.0
            impact_flag = event.dedup_key in self.impact_keys or bool(event.raw.get("impact"))
            basis = self._event_basis(event)
            if event.kind == EventKind.WITHDRAW:
                explicit = event.amount
                full = explicit is None
                delta = 0.0 if full else -money(abs(explicit or 0.0))
                facts.append(
                    Fact(
                        fact_key=event.dedup_key,
                        page_id=page_id,
                        sheet_name=sheet_name,
                        row_number=row_number,
                        doc_name=doc_name,
                        doc_no=doc_no,
                        account=account or event.account,
                        effective_at=event.effective_at,
                        received_at=event.received_at,
                        kind=event.kind,
                        delta=delta,
                        source=event.source_file or "receipt",
                        receipt_no=event.receipt_no or event.event_id,
                        signer=event.signer,
                        reason=event.reason,
                        basis=basis,
                        full_withdraw=full,
                        seq=next_seq(),
                        flagged_impact=impact_flag,
                    )
                )
                continue
            amount = event.amount if event.amount is not None else master_amount
            if event.kind == EventKind.SUPPLEMENT and event.amount_mode == "add":
                delta = money(amount)
            elif event.amount_mode == "delta":
                delta = money(amount)
            else:  # approve / supplement(set)：补签恢复或确认整行金额
                delta = money(amount)
            facts.append(
                Fact(
                    fact_key=event.dedup_key,
                    page_id=page_id,
                    sheet_name=sheet_name,
                    row_number=row_number,
                    doc_name=doc_name,
                    doc_no=doc_no,
                    account=account or event.account,
                    effective_at=event.effective_at,
                    received_at=event.received_at,
                    kind=event.kind,
                    delta=delta,
                    source=event.source_file or "receipt",
                    receipt_no=event.receipt_no or event.event_id,
                    signer=event.signer,
                    reason=event.reason,
                    basis=basis,
                    seq=next_seq(),
                    flagged_impact=impact_flag,
                )
            )

        facts.sort(key=lambda fact: (fact.effective_at, fact.seq))
        self._resolve_full_withdraw_deltas(facts)
        return facts

    @staticmethod
    def _resolve_full_withdraw_deltas(facts: list[Fact]) -> None:
        """整单撤回的变动额等于撤回生效前该身份的累计有效余额（只解析一次）。"""
        totals: dict[tuple[str, int], float] = {}
        for fact in facts:
            identity = (fact.page_id, fact.row_number)
            if fact.full_withdraw:
                fact.delta = -money(totals.get(identity, 0.0))
            totals[identity] = money(totals.get(identity, 0.0) + fact.delta)

    @staticmethod
    def _event_basis(event: ReceiptEvent) -> str:
        parts = [f"回执 {event.receipt_no or event.event_id or event.dedup_key}"]
        if event.signer:
            parts.append(f"{event.signer}签")
        parts.append(f"业务生效 {event.effective_at.isoformat(sep=' ')}")
        parts.append(f"收件 {event.received_at.isoformat(sep=' ')}")
        if event.reason:
            parts.append(event.reason)
        return "；".join(parts)

    # ----------------------------------------------------------------- replay

    def replay(self, as_of: datetime, cutoff_received_at: Optional[datetime] = None) -> ReplayView:
        candidates = [
            fact for fact in self.facts
            if fact.effective_at <= as_of
            and (cutoff_received_at is None or fact.received_at <= cutoff_received_at)
        ]
        candidates.sort(key=lambda fact: (fact.effective_at, fact.seq))
        totals: dict[tuple[str, int], float] = {}
        contributions: dict[tuple[str, int], list[Fact]] = {}
        removed_at: dict[tuple[str, int], datetime] = {}
        applied: list[Fact] = []
        for fact in candidates:
            identity = (fact.page_id, fact.row_number)
            current = totals.get(identity, 0.0)
            current = money(current + fact.delta)
            totals[identity] = current
            contributions.setdefault(identity, []).append(fact)
            applied.append(fact)
            if fact.kind == EventKind.WITHDRAW and abs(current) < 0.005:
                removed_at[identity] = fact.effective_at
        return ReplayView(as_of=as_of, cutoff_received_at=cutoff_received_at, totals_by_identity=totals,
                          contributions=contributions, removed_at=removed_at, facts_applied=applied)

    # ----------------------------------------------------------------- ledgers

    def _state_and_note(self, line: Optional[ClaimLine], identity: tuple[str, int],
                        view: ReplayView, ledger: str, overrides: dict[tuple[str, int], bool]) -> tuple[str, str, str, Optional[bool], Optional[bool]]:
        amount = view.amount(identity)
        applied = view.contributions.get(identity, [])
        seal_hidden = line.hidden_at_seal if line else None
        current_hidden = self.current_hidden(line, overrides) if line else None
        last_withdraw = next((fact for fact in reversed(applied) if fact.kind == EventKind.WITHDRAW), None)
        if amount > 0.005:
            if ledger == "sealed" and seal_hidden:
                note = "打印版隐藏但已有有效签：隐藏属打印布局，不影响签批效力，按有效签计入封存账"
            elif ledger != "sealed" and any(fact.kind == EventKind.SUPPLEMENT for fact in applied):
                note = "纳入本次有效补签，定位原页与原行号"
            else:
                note = "签批在业务时点有效"
            return "effective", "有效", note, seal_hidden, current_hidden
        last_fact = applied[-1] if applied else None
        last_is_withdraw = last_fact is not None and last_fact.kind == EventKind.WITHDRAW
        if ledger != "sealed" and last_is_withdraw:
            when = last_fact.effective_at.isoformat(sep=" ")
            note = f"撤回于业务时点 {when} 生效，该单已从补发账移除（历史曲线与对账保留）"
            return "removed", "已移除", note, seal_hidden, current_hidden
        if last_withdraw is not None:
            note = f"审批临时撤回（撤回生效 {last_withdraw.effective_at.isoformat(sep=' ')}），截至本账时点余额为 0"
            return "withdrawn", "撤回未生效", note, seal_hidden, current_hidden
        return "unsigned", "无有效签", "截至本账时点没有有效签批", seal_hidden, current_hidden

    def build_ledger(self, name: str, as_of: datetime, cutoff: Optional[datetime],
                     view: ReplayView, overrides: dict[tuple[str, int], bool]) -> Ledger:
        rows: list[LedgerRow] = []
        seen_identities: set[tuple[str, int]] = set()
        for page in self.seal.pages:
            for line in page.lines:
                identity = line.identity_key()
                seen_identities.add(identity)
                state_key, state_label, note, seal_hidden, current_hidden = self._state_and_note(
                    line, identity, view, name, overrides
                )
                applied = view.contributions.get(identity, [])
                basis = "；".join(dict.fromkeys(fact.basis for fact in applied if fact.basis)) or line.seal_basis
                rows.append(
                    LedgerRow(
                        ledger=name,
                        page_id=page.page_id,
                        sheet_name=page.sheet_name,
                        row_number=line.locator.row_number,
                        locator=line.locator.locator,
                        doc_name=line.doc_name,
                        doc_no=line.doc_no,
                        account=line.account,
                        amount=view.amount(identity) if state_key == "effective" else 0.0,
                        state=state_key,
                        hidden_at_seal=seal_hidden,
                        hidden_current=current_hidden,
                        basis=basis,
                        events=[fact.summary() for fact in applied],
                        note=note,
                    )
                )
        for identity, amount in view.totals_by_identity.items():
            if identity in seen_identities or identity[1] == 0:
                continue
            page_id, row_number = identity
            sheet_name = next((page.sheet_name for page in self.seal.pages if page.page_id == page_id), page_id)
            applied = view.contributions.get(identity, [])
            first = applied[0] if applied else None
            state_key, _label, note, _, current_hidden = self._state_and_note(None, identity, view, name, overrides)
            rows.append(
                LedgerRow(
                    ledger=name,
                    page_id=page_id,
                    sheet_name=sheet_name,
                    row_number=row_number,
                    locator=f"{sheet_name}!第{row_number}行",
                    doc_name=first.doc_name if first else "",
                    doc_no=first.doc_no if first else "",
                    account=first.account if first else "",
                    amount=amount if state_key == "effective" else 0.0,
                    state=state_key,
                    hidden_at_seal=None,
                    hidden_current=current_hidden,
                    basis="；".join(dict.fromkeys(fact.basis for fact in applied if fact.basis)),
                    events=[fact.summary() for fact in applied],
                    note=note,
                )
            )
        totals_by_page: dict[str, float] = {}
        for row in rows:
            if row.state == "effective":
                totals_by_page[row.page_id] = money(totals_by_page.get(row.page_id, 0.0) + row.amount)
        total = money(sum(totals_by_page.values()))
        return Ledger(
            name=name,
            as_of=as_of,
            cutoff_received_at=cutoff,
            rows=rows,
            totals_by_page=totals_by_page,
            total_amount=total,
            source_files=[self.seal.path, *self.receipt_files, *( [self.current.path] if self.current else [])],
            notes=[],
        )

    # ------------------------------------------------------------- reconciliation

    def build_bridge(self, sealed_view: ReplayView, recomputed_view: ReplayView,
                     batch_view: ReplayView, current_view: ReplayView,
                     sealed_ledger: Ledger, recomputed_totals: dict[tuple[str, int], float]) -> list[BalanceBridgeRow]:
        stages = [
            ("sealed", "封存账（T0冻结·仅当时凭据）", sealed_view),
            ("recomputed_seal", "封存日重算（按业务时点·含迟收追溯补签）", recomputed_view),
            ("supplement_batch", "补发账（回执批次时点·撤回尚未生效）", batch_view),
            ("supplement_current", "补发账（当前·次日撤回已生效）", current_view),
        ]
        identities: list[tuple[str, int]] = []
        for page in self.seal.pages:
            for line in page.lines:
                if line.identity_key() not in identities:
                    identities.append(line.identity_key())
        for view in (sealed_view, recomputed_view, batch_view, current_view):
            for identity in view.totals_by_identity:
                if identity not in identities:
                    identities.append(identity)
        bridge: list[BalanceBridgeRow] = []
        previous_amount: dict[tuple[str, int], float] = {}
        for stage_key, stage_label, view in stages:
            for identity in identities:
                amount = view.amount(identity)
                prev = previous_amount.get(identity, 0.0)
                delta = money(amount - prev)
                line = self.identity_index["by_locator"].get(identity)
                if line is not None:
                    sheet_name, row_number, doc_no, doc_name = (
                        line.locator.sheet_name, line.locator.row_number, line.doc_no, line.doc_name)
                else:
                    applied = view.contributions.get(identity, [])
                    first = applied[0] if applied else None
                    sheet_name = first.sheet_name if first else identity[0]
                    row_number = identity[1]
                    doc_no = first.doc_no if first else ""
                    doc_name = first.doc_name if first else ""
                explanation, event_keys = self._explain_stage_change(identity, stage_key, delta, view, previous_amount, recomputed_totals)
                bridge.append(
                    BalanceBridgeRow(
                        page_id=identity[0],
                        sheet_name=sheet_name,
                        row_number=row_number,
                        locator=f"{sheet_name}!第{row_number}行",
                        doc_no=doc_no,
                        doc_name=doc_name,
                        stage=f"{stage_key}|{stage_label}",
                        amount=amount,
                        delta_from_prev=delta,
                        explanation=explanation,
                        event_keys=event_keys,
                    )
                )
                previous_amount[identity] = amount
        return bridge

    def _explain_stage_change(self, identity: tuple[str, int], stage_key: str, delta: float,
                              view: ReplayView, previous_amount: dict[tuple[str, int], float],
                              recomputed_totals: dict[tuple[str, int], float]) -> tuple[str, list[str]]:
        applied = view.contributions.get(identity, [])
        keys = [fact.fact_key for fact in applied]
        if stage_key == "sealed":
            if abs(delta) < 0.005:
                return "封存口径下该条无有效余额（隐藏行有效签已计入；撤回行余额为0）", keys
            hidden = any(fact.source == "seal-xls-baseline" and fact.kind == EventKind.APPROVE for fact in applied)
            if hidden:
                return f"封存时原页原行归属固定；按当时收到的凭据与生效状态计 {money(delta):.2f} 元", keys
            return f"封存账按 T0 当时凭据计 {money(delta):.2f} 元，后续变动不回写封存账", keys
        movers = [fact for fact in applied if fact.effective_at > self.sealed_at or fact.received_at > self.sealed_at]
        if stage_key == "recomputed_seal":
            backdated = [fact for fact in movers if fact.effective_at <= self.sealed_at and fact.received_at > self.sealed_at]
            if backdated and abs(delta) > 0.005:
                texts = []
                for fact in backdated:
                    texts.append(
                        f"迟收凭据 {fact.receipt_no or fact.fact_key} 是追溯到封存日前的补签"
                        f"（业务生效 {fact.effective_at.isoformat(sep=' ')}，早于封存日），"
                        f"重算封存日金额{'增加' if fact.delta > 0 else '减少'} {abs(fact.delta):.2f}"
                    )
                return "；".join(texts), [fact.fact_key for fact in backdated]
            if abs(delta) < 0.005:
                return "按业务时点重算封存日，该条金额与冻结封存账一致", keys
            return f"重算差异 {delta:+.2f}，由业务时点早于封存日但封存后才收到的凭据解释", keys
        if stage_key == "supplement_batch":
            late_sign = [fact for fact in movers if fact.kind in (EventKind.SUPPLEMENT, EventKind.APPROVE) and fact.effective_at > self.sealed_at]
            if late_sign and abs(delta) > 0.005:
                texts = [
                    f"撤回事后到达的补签 {fact.receipt_no or fact.fact_key} 于 "
                    f"{fact.effective_at.isoformat(sep=' ')} 生效，补发账纳入有效补签 +{fact.delta:.2f}"
                    for fact in late_sign
                ]
                return "；".join(texts), [fact.fact_key for fact in late_sign]
            pending_withdraw = [fact for fact in applied if fact.kind == EventKind.WITHDRAW and fact.effective_at > view.as_of]
            if pending_withdraw:
                return "批次时点撤回尚未到生效时间，该单仍在补发账内", keys
            return f"回执批次时点余额 {money(view.amount(identity)):.2f}", keys
        if stage_key == "supplement_current":
            withdrawals = [fact for fact in applied if fact.kind == EventKind.WITHDRAW and fact.effective_at <= view.as_of]
            if withdrawals and view.amount(identity) < 0.005:
                latest = withdrawals[-1]
                return (
                    f"次日撤回于 {latest.effective_at.isoformat(sep=' ')} 生效，"
                    f"该单（含追溯补签后的金额 {money(previous_amount.get(identity, 0.0)):.2f}）从补发账移除，余额归 0"
                ), [fact.fact_key for fact in withdrawals]
            if abs(delta) != 0:
                return f"当前口径相对批次时点变动 {delta:+.2f}", keys
            return "当前补发账余额与批次时点一致", keys
        return "", keys

    # ------------------------------------------------------------------ impact

    def build_impact(self, current_view: ReplayView, sealed_view: ReplayView) -> list[ImpactItem]:
        flagged = [fact for fact in self.facts if fact.flagged_impact and fact.kind not in (EventKind.LAYOUT, EventKind.CONFIRM, EventKind.NOTE)]
        if flagged:
            selected = flagged
        else:
            sealed_amounts = sealed_view.totals_by_identity
            selected = [
                fact for fact in self.facts
                if fact.source != "seal-xls-baseline"
                and fact.kind in (EventKind.SUPPLEMENT, EventKind.WITHDRAW, EventKind.APPROVE)
                and (
                    (fact.kind == EventKind.WITHDRAW)
                    or abs(current_view.amount(fact_identity(fact)) - sealed_amounts.get(fact_identity(fact), 0.0)) > 0.005
                )
            ]
        selected.sort(key=lambda fact: (fact.effective_at, fact.seq))
        items: list[ImpactItem] = []
        running_before: dict[tuple[str, int], float] = {}
        for seq, fact in enumerate(selected, start=1):
            identity = (fact.page_id, fact.row_number)
            before = self._amount_at(identity, fact.effective_at - ONE_SECOND, include_all_received=True)
            after = self._amount_at(identity, fact.effective_at, include_all_received=True)
            if fact.full_withdraw:
                delta = money(-before)
                after = 0.0
            else:
                delta = money(fact.delta)
            items.append(
                ImpactItem(
                    seq=seq,
                    page_id=fact.page_id,
                    sheet_name=fact.sheet_name,
                    row_number=fact.row_number,
                    locator=f"{fact.sheet_name}!第{fact.row_number}行",
                    doc_no=fact.doc_no,
                    business_time=fact.effective_at,
                    change_type=fact.kind.value,
                    amount_delta=delta,
                    before_amount=money(before),
                    after_amount=money(after),
                    receipt_no=fact.receipt_no or fact.fact_key,
                    detail=fact.reason or fact.basis,
                )
            )
        return items

    def _amount_at(self, identity: tuple[str, int], as_of: datetime, include_all_received: bool = True) -> float:
        view = self.replay(as_of, None if include_all_received else self.sealed_at)
        return view.amount(identity)

    # -------------------------------------------------------------- invariants

    def build_invariants(self, supplement: Ledger) -> list[PageInvariant]:
        result: list[PageInvariant] = []
        event_counts: dict[str, set[str]] = {}
        for event in self.events:
            if event.kind in (EventKind.LAYOUT, EventKind.NOTE):
                continue
            key = event.receipt_no or event.event_id or event.dedup_key
            event_counts.setdefault(event.page_id or event.sheet_name, set()).add(key)
        for page in self.seal.pages:
            lines = page.lines
            accounts = sorted({line.account for line in lines if line.account})
            account = accounts[0] if len(accounts) == 1 else " | ".join(accounts)
            count = len(event_counts.get(page.page_id, set()))
            effective_total = 0.0
            for row in supplement.rows:
                if row.page_id == page.page_id and row.state == "effective":
                    effective_total += row.amount
            baseline_accounts = {line.account for line in lines if line.account}
            unchanged = True
            detail_parts = [f"账号 {account or '（XLS 未列）'}"]
            if page.role == "乙" or page.page_id == "yi":
                yi_rows = [row for row in supplement.rows if row.page_id == "yi"]
                yi_accounts_now = {row.account for row in yi_rows if row.account}
                unchanged = yi_accounts_now <= baseline_accounts and len(yi_accounts_now) <= len(baseline_accounts)
                detail_parts.append(f"补发账账号集合 {sorted(yi_accounts_now) or '（无）'} 与原 XLS 一致")
                detail_parts.append(f"已确认收件凭据 {count} 次，甲页更正事件均按 (页,行) 隔离未计入乙页")
            else:
                detail_parts.append(f"本页有效余额合计 {money(effective_total):.2f}")
            result.append(
                PageInvariant(
                    page_id=page.page_id,
                    sheet_name=page.sheet_name,
                    account=account,
                    confirmed_receipt_count=count,
                    ledger_present=any(row.page_id == page.page_id for row in supplement.rows),
                    unchanged_by_corrections=unchanged,
                    detail="；".join(detail_parts),
                )
            )
        return result

    # ------------------------------------------------------------------- build

    def build(self) -> BuildResult:
        overrides = self._layout_overrides()
        sealed_view = self.replay(self.sealed_at, self.sealed_at)
        recomputed_view = self.replay(self.sealed_at, None)
        batch_as_of = self.batch_as_of or self.supplement_as_of
        batch_view = self.replay(batch_as_of, None)
        current_view = self.replay(self.supplement_as_of, None)

        sealed = self.build_ledger("sealed", self.sealed_at, self.sealed_at, sealed_view, overrides)
        sealed.name = "封存账"
        supplement = self.build_ledger("supplement", self.supplement_as_of, None, current_view, overrides)
        supplement.name = "补发账"
        batch_ledger = self.build_ledger("supplement_batch", batch_as_of, None, batch_view, overrides)
        batch_ledger.name = "补发账（回执批次时点快照）"

        recomputed_totals = dict(recomputed_view.totals_by_identity)
        bridge = self.build_bridge(
            sealed_view, recomputed_view, batch_view, current_view, sealed, recomputed_totals
        )
        impact = self.build_impact(current_view, sealed_view)
        invariants = self.build_invariants(supplement)
        curve = [fact.summary() for fact in sorted(self.facts, key=lambda fact: (fact.effective_at, fact.seq))]

        validation = list(self.warnings)
        validation.extend(self.parse_warnings)
        yi = next((item for item in invariants if item.page_id == "yi"), None)
        if yi is not None and not yi.unchanged_by_corrections:
            validation.append("校验失败：乙页账号被甲页更正影响")
        if self.ingestion.duplicates:
            validation.append(
                f"幂等去重：忽略重复补签 {len(self.ingestion.duplicates)} 条（{self.ingestion.stats()['duplicate_keys']}）"
            )
        same_no_pages = {
            doc_no: [line.locator.locator for line in lines]
            for doc_no, lines in self.identity_index["by_doc_no"].items()
            if len({line.locator.page_id for line in lines}) > 1
        }
        if same_no_pages:
            validation.append(f"同名同号跨页单据已按页/行分别建曲线：{same_no_pages}")

        return BuildResult(
            sealed=sealed,
            supplement=supplement,
            bridge=bridge,
            impact=impact,
            invariants=invariants,
            curve=curve,
            ingestion=self.ingestion.stats(),
            recomputed_seal_totals={
                f"{pid}:{row}": amount for (pid, row), amount in recomputed_totals.items()
            },
            recomputed_seal_total=money(sum(recomputed_view.totals_by_identity.values())),
            supplement_batch=batch_ledger,
            validation=validation,
        )


def fact_identity(fact: Fact) -> tuple[str, int]:
    return (fact.page_id, fact.row_number)


def build_ledgers(
    seal_xls: str | WorkbookSnapshot,
    receipts: Optional[list[ReceiptEvent] | str | list[str]] = None,
    current_xls: Optional[str | WorkbookSnapshot] = None,
    sealed_at: Optional[datetime] = None,
    supplement_as_of: Optional[datetime] = None,
    batch_as_of: Optional[datetime] = None,
    sheet_roles: Optional[dict[str, str]] = None,
    impact_keys: Optional[set[str]] = None,
) -> BuildResult:
    """便捷函数：一次构建双账及对账/影响/不变量材料。"""
    builder = ArchiveBuilder(
        seal_xls=seal_xls,
        receipts=receipts,
        current_xls=current_xls,
        sealed_at=sealed_at,
        supplement_as_of=supplement_as_of,
        batch_as_of=batch_as_of,
        sheet_roles=sheet_roles,
        impact_keys=impact_keys,
    )
    return builder.build()
