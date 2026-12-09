"""GSB1109-PERSONAL-62969 签约达成率工作簿的领域引擎。

核心约定（对应任务书的每条对账要求）：

* 资格与签约都有稳定身份（``qual_id`` / ``sign_id``），更正只追加新版本，
  重发同一更正单按幂等键忽略，绝不增件。
* 每个稳定身份在任一发行版本中只取“当前有效版本”参与汇总；历史版本与
  作废/撤回记录全部保留在台账与审计页，可追原记录、可回查纸件原值。
* 月度名额以 ``(业务月, 资格稳定ID)`` 去重：一个资格即使有跨部门签收，
  也按批准的范围优先级在该月只占一个有效名额。
* 月份状态四分流：``achieved``（有资格且有签约）、``zero_signed``
  （有资格但无人签约，率为 0/n）、``no_qualification``（完全没有可用
  资格，无从统计，显示独立状态“无可用资格”而不是 0）、
  ``pending_review``（同一名额出现无法按优先级消解的区域挂接争议，
  最终版标“待核”，前版留存）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any, Iterable

ENGINE_VERSION = "1.0.0"

# 月份状态码 -> 正式页中文标签
STATUS_ACHIEVED = "achieved"
STATUS_ZERO_SIGNED = "zero_signed"
STATUS_NO_QUALIFICATION = "no_qualification"
STATUS_PENDING = "pending_review"

STATUS_LABELS = {
    STATUS_ACHIEVED: "可统计·已达成",
    STATUS_ZERO_SIGNED: "可统计·有资格未签约",
    STATUS_NO_QUALIFICATION: "无可用资格·无从统计",
    STATUS_PENDING: "待核·争议挂接",
}

# 资格版本生命周期
QUAL_ACTIVE = "active"
QUAL_WITHDRAWN = "approved_withdrawn"        # 经批准退出
QUAL_RANGE_SUPERSEDED = "range_superseded"  # 新版范围未延续
QUAL_DRAFT = "draft"                        # 草稿/中间态，不进正式页

QUAL_STATUS_LABELS = {
    QUAL_ACTIVE: "有效",
    QUAL_WITHDRAWN: "已批准退出",
    QUAL_RANGE_SUPERSEDED: "范围修订被替代",
    QUAL_DRAFT: "草稿(不进正式页)",
}

# 签约版本状态
SIGN_SIGNED = "signed"
SIGN_VOID = "voided"
SIGN_WITHDRAWN = "withdrawn"
SIGN_PENDING = "pending"

SIGN_STATUS_LABELS = {
    SIGN_SIGNED: "已签",
    SIGN_VOID: "已作废",
    SIGN_WITHDRAWN: "已撤回",
    SIGN_PENDING: "待核",
}

ROW_OFFICIAL = "official"
ROW_COPY_DUPLICATE = "copy_duplicate"

# 范围优先级（数字越小优先级越高；来自经批准的范围优先级表）
DEFAULT_SCOPE_PRIORITY: dict[str, int] = {
    "SCOPE-HQ": 1,
    "SCOPE-EAST": 2,
    "SCOPE-WEST": 3,
    "SCOPE-DEPT-E1": 4,
    "SCOPE-DEPT-W2": 5,
}

SCOPE_NAMES = {
    "SCOPE-HQ": "总部",
    "SCOPE-EAST": "华东区域",
    "SCOPE-WEST": "华西区域",
    "SCOPE-DEPT-E1": "华东渠道一部",
    "SCOPE-DEPT-W2": "华西直销二部",
}


@dataclass(frozen=True)
class QualVersion:
    """资格的一个不可变版本。"""

    qual_id: str
    version: int
    month: str
    scope_code: str
    group: str
    status: str = QUAL_ACTIVE
    range_revision: str = "RANGE-V1"
    approved_scopes: tuple[tuple[str, int], ...] = ()
    valid_from: str = ""
    valid_to: str | None = None
    evidence: str = ""
    release_id: str = ""
    correction_id: str | None = None
    idem_key: str | None = None
    priority_state: str = "resolved"  # resolved | pending_review（优先级修订未批）
    note: str = ""

    def priority_of(self, scope_code: str) -> int | None:
        for code, rank in self.approved_scopes:
            if code == scope_code:
                return rank
        return DEFAULT_SCOPE_PRIORITY.get(scope_code)


@dataclass(frozen=True)
class SignVersion:
    """签约的一个不可变版本（稳定身份 sign_id，版本递增）。"""

    sign_id: str
    version: int
    qual_id: str
    qual_version: int | None
    sign_date: str
    attrib_month: str
    scope_code: str
    region: str
    dept: str
    status: str = SIGN_SIGNED
    paper_doc: str = ""
    release_id: str = ""
    correction_id: str | None = None
    idem_key: str | None = None
    row_kind: str = ROW_OFFICIAL
    copy_of: str | None = None
    note: str = ""


@dataclass(frozen=True)
class CorrectionRecord:
    """更正/审批事件台账行（含重发与草稿中间态）。"""

    event_id: str
    kind: str  # move_signing | amend_scope_range | approve_exit | shift_withdrawal | append_batch | resend
    idem_key: str
    target_ids: tuple[str, ...]
    version_change: str
    approval_state: str  # draft | approved | issued
    occurred_at: str
    release_id: str
    resend_count: int = 0
    result: str = "已产生新版本"
    enters_official_page: bool = True
    detail: str = ""


@dataclass(frozen=True)
class PaperRecord:
    """早先签发的纸件/签发证据登记，保留当时取值与有效范围。"""

    paper_id: str
    paper_type: str  # summary | signing | notice
    release_id: str
    issued_at: str
    target_ids: tuple[str, ...]
    snapshot: dict[str, str]
    values_text: str
    scope_months: str
    valid_dates: str
    range_revision: str
    state: str  # 有效 | 被新版替代·原件留存可查 | 待核通知
    lookup_hint: str


@dataclass(frozen=True)
class ScopePolicyRow:
    scope_code: str
    scope_name: str
    priority_rank: int
    approval_doc: str
    status: str = "有效"
    note: str = ""


@dataclass(frozen=True)
class ConflictClaim:
    conflict_id: str
    month: str
    qual_id: str
    region_a: str
    sign_a: str
    region_b: str
    sign_b: str
    trigger_event: str
    resolution: str
    release_status: str
    action: str


@dataclass
class Slot:
    """一个 (业务月, 资格稳定ID) 去重后的有效名额。"""

    month: str
    qual_id: str
    qual_version: int
    scope_code: str
    group: str
    counts_denominator: bool
    counts_numerator: bool
    winner_sign_id: str | None
    winner_scope: str | None
    conflict_code: str | None
    claims: list[dict[str, Any]]
    excluded_reason: str | None
    row_hash: str


@dataclass
class MonthStat:
    month: str
    denominator: int
    numerator: int
    conflict_slots: int
    status: str
    rate_text: str
    rate_value: float | None
    fingerprint: str


@dataclass
class Evaluation:
    case_id: str
    release_id: str
    release_status: str  # issued | pending_review
    months: list[MonthStat]
    slots: list[Slot]
    excluded_rows: list[dict[str, Any]]
    conflicts: list[dict[str, Any]]
    fingerprint: str
    engine_version: str = ENGINE_VERSION

    def month_map(self) -> dict[str, MonthStat]:
        return {item.month: item for item in self.months}

    def to_cache_dict(self) -> dict[str, Any]:
        return {
            "task": "GSB1109-PERSONAL-62969",
            "engine_version": self.engine_version,
            "case_id": self.case_id,
            "release_id": self.release_id,
            "release_status": self.release_status,
            "fingerprint": self.fingerprint,
            "months": [
                {
                    "month": item.month,
                    "status": item.status,
                    "status_label": STATUS_LABELS[item.status],
                    "denominator": item.denominator,
                    "numerator": item.numerator,
                    "conflict_slots": item.conflict_slots,
                    "rate_text": item.rate_text,
                    "rate_value": item.rate_value,
                    "fingerprint": item.fingerprint,
                }
                for item in self.months
            ],
            "participating_slots": [
                {
                    "month": slot.month,
                    "qual_id": slot.qual_id,
                    "qual_version": slot.qual_version,
                    "scope": slot.scope_code,
                    "group": slot.group,
                    "denominator": int(slot.counts_denominator),
                    "numerator": int(slot.counts_numerator),
                    "winner_sign_id": slot.winner_sign_id,
                    "winner_scope": slot.winner_scope,
                    "conflict_code": slot.conflict_code,
                    "claims": slot.claims,
                    "row_hash": slot.row_hash,
                }
                for slot in self.slots
            ],
            "excluded_rows": self.excluded_rows,
            "conflicts": self.conflicts,
        }


def rate_text(numerator: int, denominator: int) -> str:
    return f"{numerator}/{denominator}"


def _row_hash(parts: Iterable[Any]) -> str:
    raw = "|".join(str(part) for part in parts)
    return sha256(raw.encode("utf-8")).hexdigest()[:16]


def resolve_current_qual_versions(quals: Iterable[QualVersion]) -> dict[str, QualVersion]:
    """每个资格稳定ID取版本号最大的可见版本（草稿不参与）。"""
    current: dict[str, QualVersion] = {}
    for qual in quals:
        if qual.status == QUAL_DRAFT:
            continue
        incumbent = current.get(qual.qual_id)
        if incumbent is None or qual.version > incumbent.version:
            current[qual.qual_id] = qual
    return current


def resolve_current_sign_versions(signs: Iterable[SignVersion]) -> dict[str, SignVersion]:
    """每个签约稳定ID取最新官方版本；复制副本行永不作为独立身份参与。"""
    current: dict[str, SignVersion] = {}
    for sign in signs:
        if sign.row_kind == ROW_COPY_DUPLICATE:
            continue
        incumbent = current.get(sign.sign_id)
        if incumbent is None or sign.version > incumbent.version:
            current[sign.sign_id] = sign
    return current


def evaluate_case(
    case_id: str,
    release_id: str,
    months: list[str],
    quals: list[QualVersion],
    signs: list[SignVersion],
    conflicts_declared: list[ConflictClaim] | None = None,
) -> Evaluation:
    """按统一规则计算一个发行版本的月度汇总与规范参与行。"""
    current_quals = resolve_current_qual_versions(quals)
    current_signs = resolve_current_sign_versions(signs)
    conflicts_declared = conflicts_declared or []

    excluded_rows: list[dict[str, Any]] = []
    slots: dict[tuple[str, str], Slot] = {}

    # 1) 名额骨架：当前有效资格版本，按 (业务月, 资格ID) 去重。
    for qual in sorted(current_quals.values(), key=lambda item: (item.month, item.qual_id, item.version)):
        key = (qual.month, qual.qual_id)
        if qual.status in (QUAL_WITHDRAWN, QUAL_RANGE_SUPERSEDED):
            excluded_rows.append(
                {
                    "stable_id": qual.qual_id,
                    "version": qual.version,
                    "kind": "qualification",
                    "reason": QUAL_STATUS_LABELS[qual.status],
                    "month": qual.month,
                    "release_id": qual.release_id,
                    "correction_id": qual.correction_id,
                }
            )
            continue
        if qual.status != QUAL_ACTIVE:
            excluded_rows.append(
                {
                    "stable_id": qual.qual_id,
                    "version": qual.version,
                    "kind": "qualification",
                    "reason": f"非有效状态:{qual.status}",
                    "month": qual.month,
                }
            )
            continue
        slots[key] = Slot(
            month=qual.month,
            qual_id=qual.qual_id,
            qual_version=qual.version,
            scope_code=qual.scope_code,
            group=qual.group,
            counts_denominator=True,
            counts_numerator=False,
            winner_sign_id=None,
            winner_scope=None,
            conflict_code=None,
            claims=[],
            excluded_reason=None,
            row_hash=_row_hash(("slot", qual.month, qual.qual_id, qual.version, qual.scope_code)),
        )

    # 2) 签约挂接：同一资格的跨部门签收全部收集为主张。
    for sign in sorted(current_signs.values(), key=lambda item: (item.qual_id, item.version, item.sign_id)):
        qual = current_quals.get(sign.qual_id)
        if qual is None:
            excluded_rows.append(
                {
                    "stable_id": sign.sign_id,
                    "version": sign.version,
                    "kind": "signing",
                    "reason": f"关联资格 {sign.qual_id} 无当前有效版本",
                    "month": sign.attrib_month,
                }
            )
            continue
        key = (qual.month, qual.qual_id)
        slot = slots.get(key)
        claim = {
            "sign_id": sign.sign_id,
            "sign_version": sign.version,
            "scope_code": sign.scope_code,
            "scope_name": SCOPE_NAMES.get(sign.scope_code, sign.scope_code),
            "region": sign.region,
            "dept": sign.dept,
            "status": sign.status,
            "status_label": SIGN_STATUS_LABELS.get(sign.status, sign.status),
            "sign_date": sign.sign_date,
            "attrib_month": sign.attrib_month,
            "priority_rank": qual.priority_of(sign.scope_code),
            "paper_doc": sign.paper_doc,
        }
        if slot is None:
            # 资格已退出/被范围替代：签约不进入分母名额，留审计痕迹。
            excluded_rows.append(
                {
                    "stable_id": sign.sign_id,
                    "version": sign.version,
                    "kind": "signing",
                    "reason": f"所挂名额 {key} 已不占分母（{QUAL_STATUS_LABELS.get(qual.status, qual.status)}）",
                    "month": qual.month,
                    "qual_id": qual.qual_id,
                }
            )
            continue
        slot.claims.append(claim)

    # 3) 按批准的范围优先级消解每个名额；识别无法消解的双区域挂接。
    conflict_records: list[dict[str, Any]] = []
    pending_keys = {(item.month, item.qual_id): item for item in conflicts_declared}

    for slot in slots.values():
        key = (slot.month, slot.qual_id)
        declared = pending_keys.get(key)
        signed_claims = [claim for claim in slot.claims if claim["status"] == SIGN_SIGNED]
        approved_claims = [claim for claim in signed_claims if claim["priority_rank"] is not None]
        out_of_scope = [claim for claim in signed_claims if claim["priority_rank"] is None]
        for claim in out_of_scope:
            excluded_rows.append(
                {
                    "stable_id": claim["sign_id"],
                    "kind": "signing_claim",
                    "reason": f"签收范围 {claim['scope_code']} 不在该资格批准范围链内",
                    "month": slot.month,
                    "qual_id": slot.qual_id,
                }
            )

        dual_regions = {claim["region"] for claim in approved_claims}
        priority_pending = (
            declared is not None
            or any(claim.get("priority_rank") is None for claim in signed_claims)
            or getattr(current_quals[slot.qual_id], "priority_state", "resolved") == "pending_review"
        )

        if priority_pending and len(dual_regions) >= 2:
            slot.conflict_code = "DUAL_REGION_SAME_QUOTA"
            slot.counts_denominator = False
            slot.counts_numerator = False
            conflict_records.append(
                {
                    "conflict_id": declared.conflict_id if declared else f"CF-{slot.qual_id}",
                    "month": slot.month,
                    "qual_id": slot.qual_id,
                    "qual_version": slot.qual_version,
                    "regions": sorted(dual_regions),
                    "claims": slot.claims,
                    "trigger_event": declared.trigger_event if declared else "范围优先级修订未批准",
                    "resolution": "无法按现行批准优先级唯一消解",
                    "action": "最终版标待核，保留前版，退回核实",
                }
            )
            continue

        if approved_claims:
            winner = min(approved_claims, key=lambda claim: (claim["priority_rank"], claim["sign_id"]))
            slot.winner_sign_id = winner["sign_id"]
            slot.winner_scope = winner["scope_code"]
            slot.counts_numerator = True
            for claim in approved_claims:
                if claim["sign_id"] != winner["sign_id"]:
                    excluded_rows.append(
                        {
                            "stable_id": claim["sign_id"],
                            "kind": "deduped_cross_dept_claim",
                            "reason": (
                                f"同一名额按范围优先级由 {winner['sign_id']}"
                                f"（{winner['scope_name']}，优先级 {winner['priority_rank']}）胜出，"
                                f"本跨部门签收不重复占名额"
                            ),
                            "month": slot.month,
                            "qual_id": slot.qual_id,
                        }
                    )
        elif any(claim["status"] in (SIGN_WITHDRAWN, SIGN_VOID) for claim in slot.claims):
            # 名额存在但签约全部作废/撤回：分母保留，分子为 0。
            slot.counts_numerator = False

    # 4) 汇总到月份并赋予独立状态。
    month_stats: list[MonthStat] = []
    for month in months:
        month_slots = [slot for slot in slots.values() if slot.month == month]
        active_slots = [slot for slot in month_slots if slot.counts_denominator]
        conflict_slots = [slot for slot in month_slots if slot.conflict_code is not None]
        denominator = sum(1 for slot in active_slots)
        numerator = sum(1 for slot in active_slots if slot.counts_numerator)
        if conflict_slots:
            status = STATUS_PENDING
            rate_text_value = "待核"
            rate_value = None
        elif denominator == 0:
            status = STATUS_NO_QUALIFICATION
            rate_text_value = "—"
            rate_value = None
        elif numerator == 0:
            status = STATUS_ZERO_SIGNED
            rate_text_value = rate_text(0, denominator)
            rate_value = 0.0
        else:
            status = STATUS_ACHIEVED
            rate_text_value = rate_text(numerator, denominator)
            rate_value = numerator / denominator
        fingerprint = _row_hash(
            (
                "month",
                month,
                denominator,
                numerator,
                len(conflict_slots),
                sorted(slot.row_hash for slot in month_slots),
            )
        )
        month_stats.append(
            MonthStat(
                month=month,
                denominator=denominator,
                numerator=numerator,
                conflict_slots=len(conflict_slots),
                status=status,
                rate_text=rate_text_value,
                rate_value=rate_value,
                fingerprint=fingerprint,
            )
        )

    overall_status = STATUS_PENDING if conflict_records else "issued"
    canonical_payload = [
        [
            slot.month,
            slot.qual_id,
            slot.qual_version,
            slot.scope_code,
            slot.group,
            slot.winner_sign_id or "",
            int(slot.counts_denominator),
            int(slot.counts_numerator),
            slot.conflict_code or "OK",
            slot.row_hash,
        ]
        for slot in sorted(slots.values(), key=lambda item: (item.month, item.qual_id))
    ]
    fingerprint = sha256(
        ("GSB62969|" + release_id + "|" + json_dumps(canonical_payload)).encode("utf-8")
    ).hexdigest()

    return Evaluation(
        case_id=case_id,
        release_id=release_id,
        release_status=overall_status,
        months=month_stats,
        slots=sorted(slots.values(), key=lambda item: (item.month, item.qual_id)),
        excluded_rows=excluded_rows,
        conflicts=conflict_records,
        fingerprint=fingerprint,
    )


def json_dumps(payload: Any) -> str:
    import json

    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
