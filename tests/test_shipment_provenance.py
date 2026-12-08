# ruff: noqa: RUF001, RUF002, RUF003
"""Regression suite for shipment projection provenance on real Marshmallow dump.

任务背景（GSB1109-PERSONAL-62907）
-----------------------------------
同一条出货记录的摘要（summary）与详单（detail）都把重量显示为 ``5``，但来源不同：

* 有的栏直接读取原重量（``weight_kg``）；
* 有的栏读取内层测量并换算（``inner.mass_g`` 克 -> 千克）；
* 另一条链先尝试内层换算，换算失败后启用备用值（``weight_backup``）。

旧回归只比较显示数字，三个来源都给出 ``5`` 时照样通过；投影在摘要/详单之间
切换时，按栏名保留的关联还可能指向上一轮已被后续出件删除的原栏。

本模块用**真实的 ``marshmallow.Schema.dump``**（自定义 ``fields.Field`` 驱动，
不替换 dump 实现）补上可运行回归，逐条对应验收要求：

1. 两个可变的声明层次：``DeclarationLayers.base``（摘要基声明）与
   ``DeclarationLayers.detail``（详单继承层，同名栏改绑），每轮之间可原地
   改绑并经 ``type(...)`` 重建真实 Schema 子类（``Detail(Base)`` 继承）。
2. 每轮不同的投影：每轮以不同的 ``only=`` 投影导出，规模四轮投影两两不同。
3. 同值不同来源 + 故意扰动：基线三栏都为 5；逐源扰动后输出必须只随真实来源
   变化，台账记录每项是 ``used`` / ``read_rejected`` / ``failed``。
4. 同一原项同时供两栏、随后只删一栏：核验两栏共享同一来源的引用，删除其中
   一栏后幸存栏仍取该原项，被删栏不再出现在当前关联中。
5. 规模验收：10_000 件、每件 200 个可作来源的原栏、每轮只导 6 栏、连续四轮，
   且至少一轮“继承规则”与“投影”同时变化。
6. 调用预算：批量回归的真实 ``Schema.dump`` 调用数必须低于“逐候选单独回归”
   调用数的十分之一（本文件对两种策略都用计数包装器实测）。
7. 常驻增量：规模工作负载前后采样进程常驻内存（macOS ``task_info`` /
   Linux ``/proc/self/status``），增量不得超过 48 MiB。
8. 仅剩历史显示值、当前 dump 无法判定原项时，``ProvenanceReport`` 显式给出
   ``undetermined`` 结论并点名最后关联到的已删除原栏与候选集合。
"""

from __future__ import annotations

import ctypes
import ctypes.util
import gc
import json
import resource
import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Self
from unittest.mock import patch

if TYPE_CHECKING:
    from collections.abc import Callable

import pytest

from marshmallow import Schema, fields, missing

# ---------------------------------------------------------------------------
# 验收常量（规模门槛）
# ---------------------------------------------------------------------------

N_RECORDS = 10_000
N_SOURCE_COLUMNS = 200
EXPORT_COLUMNS_PER_ROUND = 6
N_ROUNDS = 4
MEMORY_LIMIT_MIB = 48
CALL_RATIO_DIVISOR = 10

SOURCE_IDS = tuple(f"src_{index:03d}" for index in range(N_SOURCE_COLUMNS))

USED = "used"
READ_REJECTED = "read_rejected"
FAILED = "failed"
UNRESOLVED = "unresolved"

DETERMINED = "determined"
UNDETERMINED = "undetermined"


# ---------------------------------------------------------------------------
# 来源解析：纯函数换算 + 可观测台账
# ---------------------------------------------------------------------------


class ConversionError(ValueError):
    """内层测量无法换算为出货重量。"""


def convert_grams_to_kg(raw: Any) -> float:
    if raw is None:
        raise ConversionError("inner measurement is missing (None)")
    if isinstance(raw, str):
        raise ConversionError(f"inner measurement is not numeric: {raw!r}")
    return raw / 1000.0


def resolve_candidate_outcome(kind: str, raw: Any) -> tuple[str, Any]:
    """Resolve one candidate; returns ``("ok", value)`` or ``("rejected", value)``."""
    if kind == "direct":
        return "ok", raw
    if kind in ("gkg", "positive_gkg"):
        converted = convert_grams_to_kg(raw)
        if kind == "positive_gkg" and (
            not isinstance(converted, (int, float)) or converted <= 0
        ):
            return "rejected", converted
        return "ok", converted
    raise ConversionError(f"unknown candidate kind {kind!r}")


def fetch_source(record: dict[str, Any], source_id: str) -> tuple[bool, Any]:
    """读取原栏；支持 ``inner.mass_g`` 形式的一层内层路径。"""
    if "." not in source_id:
        return source_id in record, record.get(source_id)
    top, _, tail = source_id.partition(".")
    inner = record.get(top)
    if not isinstance(inner, dict) or tail not in inner:
        return False, None
    return True, inner[tail]


@dataclass(frozen=True)
class Attempt:
    round_id: int
    view: str
    column: str
    source_id: str
    status: str
    detail: str = ""
    value: Any = None


class ProvenanceLedger:
    """记录每次候选来源尝试。

    功能场景使用 ``detailed=True`` 保留完整事件序列；规模场景使用
    ``detailed=False`` 只保留聚合计数与少量样本，避免台账本身占用内存。
    """

    def __init__(self, *, detailed: bool = True, sample_cap: int = 32) -> None:
        self.detailed = detailed
        self.attempts: list[Attempt] = []
        self.counts: dict[tuple[Any, ...], int] = {}
        self.samples: list[Attempt] = []
        self._sample_cap = sample_cap

    def record(self, attempt: Attempt) -> None:
        key = (
            attempt.round_id,
            attempt.view,
            attempt.column,
            attempt.source_id,
            attempt.status,
        )
        self.counts[key] = self.counts.get(key, 0) + 1
        if self.detailed:
            self.attempts.append(attempt)
        elif len(self.samples) < self._sample_cap:
            self.samples.append(attempt)

    def attempts_for(
        self,
        round_id: int,
        column: str | None = None,
        *,
        view: str | None = None,
    ) -> list[Attempt]:
        return [
            attempt
            for attempt in self.attempts
            if attempt.round_id == round_id
            and (column is None or attempt.column == column)
            and (view is None or attempt.view == view)
        ]


Candidate = tuple[str, str]
CandidateChain = tuple[Candidate, ...]


class ProvenanceWeightField(fields.Field):
    """真实 Marshmallow 字段：按候选链解析来源并向台账报告每一次尝试。

    ``_CHECK_ATTRIBUTE = False`` 让 Marshmallow 把整条出货记录交给
    :meth:`_serialize`，由候选链自行决定读取哪个原栏（直接读 / 内层换算 /
    失败后备用）。
    """

    _CHECK_ATTRIBUTE = False

    def __init__(
        self,
        ledger: ProvenanceLedger,
        *,
        round_id: int,
        view: str,
        column: str,
        candidates: list[Candidate] | CandidateChain,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._prov_ledger = ledger
        self._prov_round = round_id
        self._prov_view = view
        self._prov_column = column
        self._prov_candidates = tuple(candidates)

    def _emit(
        self, source_id: str, status: str, detail: str = "", value: Any = None
    ) -> None:
        self._prov_ledger.record(
            Attempt(
                round_id=self._prov_round,
                view=self._prov_view,
                column=self._prov_column,
                source_id=source_id,
                status=status,
                detail=detail,
                value=value,
            )
        )

    def _serialize(self, value: Any, attr: str | None, obj: Any, **kwargs: Any) -> Any:
        for source_id, kind in self._prov_candidates:
            found, raw = fetch_source(obj, source_id)
            if not found:
                self._emit(source_id, FAILED, "source_missing")
                continue
            try:
                outcome, resolved = resolve_candidate_outcome(kind, raw)
            except (ValueError, TypeError) as exc:
                self._emit(source_id, FAILED, f"{type(exc).__name__}: {exc}")
                continue
            if outcome == "rejected":
                self._emit(
                    source_id,
                    READ_REJECTED,
                    f"non-positive converted value {resolved!r}",
                    value=resolved,
                )
                continue
            self._emit(source_id, USED, "selected source", value=resolved)
            return resolved
        self._emit(self._prov_column, UNRESOLVED, "all candidates failed")
        return missing


# ---------------------------------------------------------------------------
# 两个可变的声明层次 + 真实 Marshmallow 继承重建
# ---------------------------------------------------------------------------


@dataclass
class LayerRules:
    """一个声明层次上的可变栏绑定：输出栏名 -> 候选来源链。"""

    bindings: dict[str, list[Candidate]] = field(default_factory=dict)


@dataclass
class DeclarationLayers:
    """两层可变声明：base 为摘要基层，detail 为继承改绑的详单层。"""

    base: LayerRules = field(default_factory=LayerRules)
    detail: LayerRules = field(default_factory=LayerRules)


def make_provenance_schema(
    layers: DeclarationLayers,
    ledger: ProvenanceLedger,
    *,
    round_id: int,
    view: str,
    name: str = "ShipmentProjection",
) -> tuple[type[Schema], type[Schema]]:
    """按当前规则重建真实 Schema 子类。

    返回 ``(BaseSchema, DetailSchema)``，其中 ``DetailSchema`` 继承
    ``BaseSchema`` 并以同名新字段改绑——这就是 Marshmallow 声明继承中
    同名栏改绑的真实机制。生成类关闭类注册表，避免规模验收污染全局 registry。
    """

    base_fields = {
        column: ProvenanceWeightField(
            ledger,
            round_id=round_id,
            view=view,
            column=column,
            candidates=chain,
        )
        for column, chain in layers.base.bindings.items()
    }
    detail_fields = {
        column: ProvenanceWeightField(
            ledger,
            round_id=round_id,
            view=view,
            column=column,
            candidates=chain,
        )
        for column, chain in layers.detail.bindings.items()
    }
    meta = type("ProjectionMeta", (), {"register": False})
    base_schema = type(f"{name}Base", (Schema,), {"Meta": meta, **base_fields})
    detail_schema = type(
        f"{name}Detail",
        (base_schema,),
        {"Meta": meta, **detail_fields},
    )
    return base_schema, detail_schema


def effective_chain(
    layers: DeclarationLayers,
    column: str,
    schema_layer: str,
) -> CandidateChain:
    if schema_layer == "detail" and column in layers.detail.bindings:
        return tuple(layers.detail.bindings[column])
    return tuple(layers.base.bindings[column])


# ---------------------------------------------------------------------------
# 关联表：每轮从真实 dump 重建；旧的按 (view, 栏名) 留存缓存作为反例
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ColumnAssociation:
    round_id: int
    view: str
    column: str
    schema_layer: str
    source_id: str
    chain: CandidateChain
    status: str
    display_value: Any


@dataclass
class RoundSnapshot:
    round_id: int
    view: str
    projection: tuple[str, ...]
    available_sources: frozenset[str]
    associations: dict[str, ColumnAssociation]
    output: Any


@dataclass
class RoundResult:
    round_id: int
    view: str
    projection: tuple[str, ...]
    output: dict[str, Any]
    schema: Schema
    snapshot: RoundSnapshot


class AssociationTable:
    """按轮次保存快照的权威关联表；当前关联只取自最新一轮真实 dump。"""

    def __init__(self) -> None:
        self.snapshots: list[RoundSnapshot] = []

    def add(self, snapshot: RoundSnapshot) -> None:
        self.snapshots.append(snapshot)

    def latest_snapshot(self) -> RoundSnapshot:
        return self.snapshots[-1]

    def current_in_latest(self, column: str) -> ColumnAssociation | None:
        return self.latest_snapshot().associations.get(column)

    def find_history(
        self,
        column: str,
        *,
        view: str | None = None,
    ) -> tuple[ColumnAssociation | None, RoundSnapshot | None]:
        for snapshot in reversed(self.snapshots):
            association = snapshot.associations.get(column)
            if association is not None and (view is None or snapshot.view == view):
                return association, snapshot
        return None, None


class LegacyViewCache:
    """旧回归的留存关联：按 ``(视图, 栏名)`` 记忆，从不按新 dump 重建。

    投影从摘要切到详单再切回摘要时，``summary/weight`` 仍返回第一轮的绑定；
    若该原栏已被中间一轮的后续出件删除，就得到指向上一次已删除栏的悬空调用。
    本类在回归中作为“缺陷模式”的可运行复现与对照。
    """

    def __init__(self) -> None:
        self._store: dict[tuple[str, str], ColumnAssociation] = {}

    def remember(self, association: ColumnAssociation) -> None:
        self._store[(association.view, association.column)] = association

    def lookup(self, view: str, column: str) -> ColumnAssociation | None:
        return self._store.get((view, column))


@dataclass
class SourceVerdict:
    column: str
    determination: str
    display_value: Any
    used_source: str | None
    candidate_sources: tuple[str, ...]
    last_known_source: str | None
    deleted_source: str | None
    reason: str


class ProvenanceReport:
    """仅剩历史显示值时的判定报告：能判定则给出来源，否则显式 undetermined。"""

    def __init__(
        self,
        table: AssociationTable,
        *,
        unavailable_sources: frozenset[str] = frozenset(),
    ) -> None:
        self.table = table
        self.unavailable_sources = unavailable_sources

    def verdict_for(self, column: str) -> SourceVerdict:
        latest = self.table.latest_snapshot()
        current = latest.associations.get(column)
        if current is not None and current.status == USED:
            return SourceVerdict(
                column=column,
                determination=DETERMINED,
                display_value=current.display_value,
                used_source=current.source_id,
                candidate_sources=(current.source_id,),
                last_known_source=current.source_id,
                deleted_source=None,
                reason=(
                    f"round {current.round_id} ({current.view}) dump 实际使用原栏 "
                    f"{current.source_id!r} 供给 {column!r}"
                ),
            )

        history = [
            snapshot.associations[column]
            for snapshot in self.table.snapshots
            if column in snapshot.associations
        ]
        candidate_sources = tuple(
            dict.fromkeys(association.source_id for association in history)
        )
        last_known = history[-1] if history else None
        deleted_source = next(
            (
                source
                for source in candidate_sources
                if source in self.unavailable_sources
            ),
            None,
        )
        historical_values = [
            association.display_value
            for association in history
            if association.display_value is not None
        ]
        display_value = historical_values[-1] if historical_values else None
        reason = (
            f"最新第 {latest.round_id} 轮投影中 {column!r} 没有成功来源，"
            f"只剩历史显示值 {display_value!r}；可能的原项为 {list(candidate_sources)}，"
            "仅凭相同数字无法判定"
        )
        if deleted_source is not None:
            reason += (
                f"；最后关联的原栏 {deleted_source!r} 已被后续出件删除，"
                "当前原项未能判定"
            )
        return SourceVerdict(
            column=column,
            determination=UNDETERMINED,
            display_value=display_value,
            used_source=None,
            candidate_sources=candidate_sources,
            last_known_source=last_known.source_id if last_known else None,
            deleted_source=deleted_source,
            reason=reason,
        )


def collect_source_ids(record: dict[str, Any]) -> frozenset[str]:
    """收集记录中实际存在的原栏 id（含一层 ``inner.*`` 路径）。"""
    ids: set[str] = set()
    for key, value in record.items():
        if isinstance(value, dict):
            for inner_key in value:
                ids.add(f"{key}.{inner_key}")
        else:
            ids.add(key)
    return frozenset(ids)


def run_single_round(
    *,
    round_id: int,
    view: str,
    layers: DeclarationLayers,
    projection: tuple[str, ...] | list[str],
    record: dict[str, Any],
    ledger: ProvenanceLedger,
    schema_layer: str = "detail",
    name: str = "ShipmentProjection",
) -> RoundResult:
    """用真实 Schema.dump 跑单条记录的一轮投影，并生成该轮关联快照。"""

    projection_tuple = tuple(projection)
    base_schema, detail_schema = make_provenance_schema(
        layers,
        ledger,
        round_id=round_id,
        view=view,
        name=name,
    )
    schema_class = detail_schema if schema_layer == "detail" else base_schema
    schema = schema_class(only=list(projection_tuple))
    output = schema.dump(record)

    associations: dict[str, ColumnAssociation] = {}
    for column in projection_tuple:
        chain = effective_chain(layers, column, schema_layer)
        used_events = ledger.attempts_for(round_id, column, view=view)
        used_events = [event for event in used_events if event.status == USED]
        if used_events:
            chosen = used_events[-1]
            association = ColumnAssociation(
                round_id=round_id,
                view=view,
                column=column,
                schema_layer=schema_layer,
                source_id=chosen.source_id,
                chain=chain,
                status=USED,
                display_value=output.get(column),
            )
        else:
            target = chain[0][0] if chain else column
            association = ColumnAssociation(
                round_id=round_id,
                view=view,
                column=column,
                schema_layer=schema_layer,
                source_id=target,
                chain=chain,
                status=UNRESOLVED,
                display_value=output.get(column),
            )
        associations[column] = association

    snapshot = RoundSnapshot(
        round_id=round_id,
        view=view,
        projection=projection_tuple,
        available_sources=collect_source_ids(record),
        associations=associations,
        output=output,
    )
    return RoundResult(
        round_id=round_id,
        view=view,
        projection=projection_tuple,
        output=output,
        schema=schema,
        snapshot=snapshot,
    )


# ---------------------------------------------------------------------------
# dump 调用计数与常驻内存采样
# ---------------------------------------------------------------------------


class DumpCallCounter:
    """包装 ``marshmallow.Schema.dump`` 统计真实调用次数，退出时原样恢复。"""

    def __init__(self) -> None:
        self.calls = 0
        self._patcher: Any = None

    def __enter__(self) -> Self:
        counter = self
        original_dump = Schema.dump

        def counted_dump(schema: Schema, obj: Any, *args: Any, **kwargs: Any) -> Any:
            counter.calls += 1
            return original_dump(schema, obj, *args, **kwargs)

        self._patcher = patch.object(Schema, "dump", counted_dump)
        self._patcher.start()
        return self

    def __exit__(
        self,
        exc_type: object,
        exc_value: object,
        traceback: object,
    ) -> Literal[False]:
        if self._patcher is not None:
            self._patcher.stop()
        return False


def current_rss_bytes() -> int:
    """返回当前进程常驻内存字节数；不支持的平台退化为 ru_maxrss。"""
    if sys.platform == "darwin":
        try:
            libc = ctypes.CDLL(ctypes.util.find_library("c"))
            buffer = ctypes.create_string_buffer(256)
            count = ctypes.c_uint32(64)
            result = libc.task_info(
                libc.mach_task_self(),
                4,  # TASK_BASIC_INFO
                buffer,
                ctypes.byref(count),
            )
            if result == 0:
                return int(ctypes.c_uint64.from_buffer(buffer, 8).value)
        except OSError:
            pass
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/self/status", encoding="ascii") as handle:
                for line in handle:
                    if line.startswith("VmRSS:"):
                        return int(line.split()[1]) * 1024
        except OSError:
            pass
    max_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(max_rss * (1024 if sys.platform.startswith("linux") else 1))


# ---------------------------------------------------------------------------
# 功能场景：三栏同值 5、不同来源、扰动
# ---------------------------------------------------------------------------


def triple_weight_record() -> dict[str, Any]:
    return {
        "shipment_id": "SHP-WEIGHT-5",
        "weight_kg": 5.0,
        "weight_backup": 5.0,
        "inner": {
            "mass_g": 5000,
            "rejected_g": -100,
            "missing_g": None,
        },
    }


def triple_layers() -> DeclarationLayers:
    return DeclarationLayers(
        base=LayerRules(
            bindings={
                "shipment_id": [("shipment_id", "direct")],
                "weight_direct": [("weight_kg", "direct")],
                "weight_converted": [("inner.mass_g", "gkg")],
                "weight_fallback": [
                    ("inner.rejected_g", "positive_gkg"),
                    ("inner.missing_g", "gkg"),
                    ("weight_backup", "direct"),
                ],
            }
        )
    )


TRIPLE_PROJECTION = (
    "shipment_id",
    "weight_direct",
    "weight_converted",
    "weight_fallback",
)


def test_regression_runs_through_real_marshmallow_dump() -> None:
    ledger = ProvenanceLedger()
    layers = triple_layers()
    with DumpCallCounter() as counter:
        result = run_single_round(
            round_id=1,
            view="summary",
            layers=layers,
            projection=TRIPLE_PROJECTION,
            record=triple_weight_record(),
            ledger=ledger,
            schema_layer="base",
            name="RealDumpSmoke",
        )
    assert counter.calls == 1
    assert isinstance(result.schema, Schema)
    assert issubclass(ProvenanceWeightField, fields.Field)
    assert result.output["weight_direct"] == 5.0
    assert result.output["weight_converted"] == 5.0
    assert result.output["weight_fallback"] == 5.0


def test_three_weight_columns_share_value_five_but_have_distinct_sources() -> None:
    ledger = ProvenanceLedger()
    result = run_single_round(
        round_id=1,
        view="summary",
        layers=triple_layers(),
        projection=TRIPLE_PROJECTION,
        record=triple_weight_record(),
        ledger=ledger,
        schema_layer="base",
        name="WeightProvenance",
    )

    assert result.output == {
        "shipment_id": "SHP-WEIGHT-5",
        "weight_direct": 5.0,
        "weight_converted": 5.0,
        "weight_fallback": 5.0,
    }

    used_sources: dict[str, list[str]] = {}
    for column in ("weight_direct", "weight_converted", "weight_fallback"):
        used_sources[column] = [
            event.source_id
            for event in ledger.attempts_for(1, column)
            if event.status == USED
        ]
    assert used_sources == {
        "weight_direct": ["weight_kg"],
        "weight_converted": ["inner.mass_g"],
        "weight_fallback": ["weight_backup"],
    }
    assert len({sources[0] for sources in used_sources.values()}) == 3

    fallback_sequence = [
        (event.source_id, event.status)
        for event in ledger.attempts_for(1, "weight_fallback")
    ]
    assert fallback_sequence == [
        ("inner.rejected_g", READ_REJECTED),
        ("inner.missing_g", FAILED),
        ("weight_backup", USED),
    ]

    converted_events = ledger.attempts_for(1, "weight_converted")
    assert [(event.source_id, event.status) for event in converted_events] == [
        ("inner.mass_g", USED)
    ]
    assert all(event.source_id != "weight_kg" for event in converted_events)


def _mutate_direct_original(record: dict[str, Any]) -> None:
    record["weight_kg"] = 7.25


def _mutate_inner_measurement(record: dict[str, Any]) -> None:
    record["inner"]["mass_g"] = 8000


def _mutate_rejected_candidate_becomes_valid(record: dict[str, Any]) -> None:
    record["inner"]["rejected_g"] = 5000


def _mutate_conversion_failure_then_backup(record: dict[str, Any]) -> None:
    record["inner"]["rejected_g"] = "broken"
    record["weight_backup"] = 9.0


def _mutate_all_sources_to_six(record: dict[str, Any]) -> None:
    record["weight_kg"] = 6.0
    record["inner"]["mass_g"] = 6000
    record["inner"]["rejected_g"] = 6000
    record["weight_backup"] = 6.0


PERTURBATION_CASES: list[
    tuple[str, Callable[[dict[str, Any]], None], dict[str, float], dict[str, str]]
] = [
    (
        "perturb_direct_original_weight",
        _mutate_direct_original,
        {"weight_direct": 7.25, "weight_converted": 5.0, "weight_fallback": 5.0},
        {
            "weight_direct": "weight_kg",
            "weight_converted": "inner.mass_g",
            "weight_fallback": "weight_backup",
        },
    ),
    (
        "perturb_inner_measurement_grams",
        _mutate_inner_measurement,
        {"weight_direct": 5.0, "weight_converted": 8.0, "weight_fallback": 5.0},
        {
            "weight_direct": "weight_kg",
            "weight_converted": "inner.mass_g",
            "weight_fallback": "weight_backup",
        },
    ),
    (
        "rejected_candidate_becomes_valid_takes_precedence",
        _mutate_rejected_candidate_becomes_valid,
        {"weight_direct": 5.0, "weight_converted": 5.0, "weight_fallback": 5.0},
        {
            "weight_direct": "weight_kg",
            "weight_converted": "inner.mass_g",
            "weight_fallback": "inner.rejected_g",
        },
    ),
    (
        "conversion_fails_and_perturbed_backup_used",
        _mutate_conversion_failure_then_backup,
        {"weight_direct": 5.0, "weight_converted": 5.0, "weight_fallback": 9.0},
        {
            "weight_direct": "weight_kg",
            "weight_converted": "inner.mass_g",
            "weight_fallback": "weight_backup",
        },
    ),
    (
        "all_sources_perturbed_to_same_value_still_distinct_origins",
        _mutate_all_sources_to_six,
        {"weight_direct": 6.0, "weight_converted": 6.0, "weight_fallback": 6.0},
        {
            "weight_direct": "weight_kg",
            "weight_converted": "inner.mass_g",
            "weight_fallback": "inner.rejected_g",
        },
    ),
]


@pytest.mark.parametrize(
    ("case_id", "mutate", "expected_values", "expected_used"),
    PERTURBATION_CASES,
    ids=[case[0] for case in PERTURBATION_CASES],
)
def test_perturbed_inputs_prove_which_source_is_actually_used(
    case_id: str,
    mutate: Callable[[dict[str, Any]], None],
    expected_values: dict[str, float],
    expected_used: dict[str, str],
) -> None:
    record = triple_weight_record()
    mutate(record)
    ledger = ProvenanceLedger()
    result = run_single_round(
        round_id=1,
        view="summary",
        layers=triple_layers(),
        projection=TRIPLE_PROJECTION,
        record=record,
        ledger=ledger,
        schema_layer="base",
        name=f"Perturb-{case_id}",
    )

    for column, expected in expected_values.items():
        assert result.output[column] == pytest.approx(expected, abs=1e-12), (
            f"{case_id}: {column} = {result.output[column]!r}, expected {expected!r}"
        )

    for column, expected_source in expected_used.items():
        used = [
            event.source_id
            for event in ledger.attempts_for(1, column)
            if event.status == USED
        ]
        assert used == [expected_source], (
            f"{case_id}: {column} used {used}, expected {[expected_source]}"
        )

    if case_id == "rejected_candidate_becomes_valid_takes_precedence":
        fallback_sequence = [
            (event.source_id, event.status)
            for event in ledger.attempts_for(1, "weight_fallback")
        ]
        assert fallback_sequence == [("inner.rejected_g", USED)]

    if case_id == "conversion_fails_and_perturbed_backup_used":
        fallback_sequence = [
            (event.source_id, event.status)
            for event in ledger.attempts_for(1, "weight_fallback")
        ]
        assert fallback_sequence == [
            ("inner.rejected_g", FAILED),
            ("inner.missing_g", FAILED),
            ("weight_backup", USED),
        ]


def test_two_mutable_declaration_layers_rebind_same_named_column() -> None:
    record = {
        "shipment_id": "SHP-LAYERS",
        "base_src": 5.0,
        "detail_src": 5.0,
        "base_src_v2": 7.0,
        "detail_src_v2": 8.0,
    }
    layers = DeclarationLayers(
        base=LayerRules(
            bindings={
                "shipment_id": [("shipment_id", "direct")],
                "weight": [("base_src", "direct")],
            }
        ),
        detail=LayerRules(bindings={"weight": [("detail_src", "direct")]}),
    )
    ledger = ProvenanceLedger()

    base_schema, detail_schema = make_provenance_schema(
        layers, ledger, round_id=1, view="layers", name="TwoLayers"
    )
    assert issubclass(detail_schema, base_schema)
    assert (
        detail_schema._declared_fields["weight"]
        is not base_schema._declared_fields["weight"]
    )

    base_output = base_schema(only=["weight"]).dump(record)
    detail_output = detail_schema(only=["weight"]).dump(record)
    assert base_output == {"weight": 5.0}
    assert detail_output == {"weight": 5.0}
    assert [
        e.source_id for e in ledger.attempts_for(1, "weight") if e.status == USED
    ] == [
        "base_src",
        "detail_src",
    ]

    layers.base.bindings["weight"] = [("base_src_v2", "direct")]
    base_result = run_single_round(
        round_id=2,
        view="layers",
        layers=layers,
        projection=("weight",),
        record=record,
        ledger=ledger,
        schema_layer="base",
        name="TwoLayers",
    )
    detail_result = run_single_round(
        round_id=2,
        view="layers",
        layers=layers,
        projection=("weight",),
        record=record,
        ledger=ledger,
        schema_layer="detail",
        name="TwoLayers",
    )
    assert base_result.output == {"weight": 7.0}
    assert detail_result.output == {"weight": 5.0}
    assert [
        e.source_id for e in ledger.attempts_for(2, "weight") if e.status == USED
    ] == [
        "base_src_v2",
        "detail_src",
    ]

    layers.detail.bindings["weight"] = [("detail_src_v2", "direct")]
    detail_v3 = run_single_round(
        round_id=3,
        view="layers",
        layers=layers,
        projection=("weight",),
        record=record,
        ledger=ledger,
        schema_layer="detail",
        name="TwoLayers",
    )
    base_v3 = run_single_round(
        round_id=3,
        view="layers",
        layers=layers,
        projection=("weight",),
        record=record,
        ledger=ledger,
        schema_layer="base",
        name="TwoLayers",
    )
    assert detail_v3.output == {"weight": 8.0}
    assert base_v3.output == {"weight": 7.0}
    assert [
        e.source_id for e in ledger.attempts_for(3, "weight") if e.status == USED
    ] == [
        "detail_src_v2",
        "base_src_v2",
    ]


# ---------------------------------------------------------------------------
# 核心回归：摘要 -> 详单 -> 摘要 的投影切换与陈旧关联
# ---------------------------------------------------------------------------


@dataclass
class SwitchPrefix:
    table: AssociationTable
    legacy: LegacyViewCache
    ledger: ProvenanceLedger
    rules: DeclarationLayers
    r1_record: dict[str, Any]
    r2_record: dict[str, Any]
    r3_deleted_record: dict[str, Any]
    r3_rebind_record: dict[str, Any]
    deleted_sources: frozenset[str]
    r1_result: RoundResult
    r2_result: RoundResult


def build_switch_prefix() -> SwitchPrefix:
    """执行 R1 摘要、R2 详单两轮，留下旧缓存与权威表。

    R2 的后续出件从记录中去掉了原栏 ``orig_direct``；R2 详单的同名
    ``weight`` 已由继承层改绑到内层换算 ``inner.mass_g``，另有
    ``weight_fallback`` 在换算失败后启用 ``backup_weight``。
    """

    ledger = ProvenanceLedger()
    r1_record = {
        "shipment_id": "SHP-SWITCH-1",
        "orig_direct": 5.0,
        "orig_direct_new": 6.0,
        "backup_weight": 5.0,
        "inner": {"mass_g": 5000, "bad_g": None},
    }
    r2_record = {key: value for key, value in r1_record.items() if key != "orig_direct"}
    r3_deleted_record = dict(r2_record)
    r3_rebind_record = dict(r2_record)

    rules = DeclarationLayers(
        base=LayerRules(
            bindings={
                "shipment_id": [("shipment_id", "direct")],
                "weight": [("orig_direct", "direct")],
            }
        ),
        detail=LayerRules(bindings={}),
    )
    table = AssociationTable()
    legacy = LegacyViewCache()

    r1_result = run_single_round(
        round_id=1,
        view="summary",
        layers=rules,
        projection=("shipment_id", "weight"),
        record=r1_record,
        ledger=ledger,
        schema_layer="base",
        name="SwitchProjection",
    )
    assert r1_result.output["weight"] == 5.0
    table.add(r1_result.snapshot)
    for association in r1_result.snapshot.associations.values():
        legacy.remember(association)

    rules.detail.bindings = {
        "weight": [("inner.mass_g", "gkg")],
        "weight_fallback": [
            ("inner.bad_g", "gkg"),
            ("backup_weight", "direct"),
        ],
    }
    r2_result = run_single_round(
        round_id=2,
        view="detail",
        layers=rules,
        projection=("shipment_id", "weight", "weight_fallback"),
        record=r2_record,
        ledger=ledger,
        schema_layer="detail",
        name="SwitchProjection",
    )
    assert r2_result.output["weight"] == 5.0
    assert r2_result.output["weight_fallback"] == 5.0

    r2_weight_sequence = [
        (event.source_id, event.status) for event in ledger.attempts_for(2, "weight")
    ]
    assert r2_weight_sequence == [("inner.mass_g", USED)]
    r2_fallback_sequence = [
        (event.source_id, event.status)
        for event in ledger.attempts_for(2, "weight_fallback")
    ]
    assert r2_fallback_sequence == [
        ("inner.bad_g", FAILED),
        ("backup_weight", USED),
    ]
    assert not [
        event
        for event in ledger.attempts
        if event.round_id == 2 and event.source_id == "orig_direct"
    ]

    table.add(r2_result.snapshot)
    for association in r2_result.snapshot.associations.values():
        legacy.remember(association)

    return SwitchPrefix(
        table=table,
        legacy=legacy,
        ledger=ledger,
        rules=rules,
        r1_record=r1_record,
        r2_record=r2_record,
        r3_deleted_record=r3_deleted_record,
        r3_rebind_record=r3_rebind_record,
        deleted_sources=frozenset({"orig_direct"}),
        r1_result=r1_result,
        r2_result=r2_result,
    )


def test_switch_back_to_summary_rebinds_to_current_declaration() -> None:
    prefix = build_switch_prefix()

    stale = prefix.legacy.lookup("summary", "weight")
    assert stale is not None
    assert stale.round_id == 1
    assert stale.source_id == "orig_direct"
    assert stale.source_id in prefix.deleted_sources

    prefix.rules.base.bindings["weight"] = [("orig_direct_new", "direct")]
    r3 = run_single_round(
        round_id=3,
        view="summary",
        layers=prefix.rules,
        projection=("shipment_id", "weight"),
        record=prefix.r3_rebind_record,
        ledger=prefix.ledger,
        schema_layer="base",
        name="SwitchProjection",
    )
    prefix.table.add(r3.snapshot)

    assert r3.output["weight"] == 6.0
    current = prefix.table.current_in_latest("weight")
    assert current is not None
    assert current.status == USED
    assert current.source_id == "orig_direct_new"

    assert stale.display_value == 5.0
    assert r3.output["weight"] != stale.display_value
    assert current.source_id not in prefix.deleted_sources

    r3_legacy_guess = prefix.legacy.lookup("summary", "weight")
    assert r3_legacy_guess is stale
    assert r3_legacy_guess.source_id == "orig_direct"


def test_historical_display_value_with_deleted_source_is_undetermined() -> None:
    prefix = build_switch_prefix()

    r3 = run_single_round(
        round_id=3,
        view="summary",
        layers=prefix.rules,
        projection=("shipment_id", "weight"),
        record=prefix.r3_deleted_record,
        ledger=prefix.ledger,
        schema_layer="base",
        name="SwitchProjection",
    )
    prefix.table.add(r3.snapshot)

    assert "weight" not in r3.output
    r3_weight_events = prefix.ledger.attempts_for(3, "weight")
    assert [(event.source_id, event.status) for event in r3_weight_events] == [
        ("orig_direct", FAILED),
        ("weight", UNRESOLVED),
    ]
    current = prefix.table.current_in_latest("weight")
    assert current is not None
    assert current.status == UNRESOLVED
    assert current.source_id == "orig_direct"

    report = ProvenanceReport(
        prefix.table,
        unavailable_sources=prefix.deleted_sources,
    )
    verdict = report.verdict_for("weight")

    assert verdict.determination == UNDETERMINED
    assert verdict.used_source is None
    assert verdict.display_value == 5.0
    assert verdict.last_known_source == "orig_direct"
    assert verdict.deleted_source == "orig_direct"
    assert "orig_direct" in verdict.candidate_sources
    assert "inner.mass_g" in verdict.candidate_sources
    assert "未能判定" in verdict.reason or "无法判定" in verdict.reason

    stale = prefix.legacy.lookup("summary", "weight")
    assert stale is not None
    assert stale.source_id == "orig_direct"
    assert stale.source_id in prefix.deleted_sources


# ---------------------------------------------------------------------------
# 同一原项同时供两栏，只删其中一栏
# ---------------------------------------------------------------------------


def test_shared_source_feeds_two_columns_and_deleting_one_keeps_other() -> None:
    ledger = ProvenanceLedger()
    record = {
        "shipment_id": "SHP-SHARED",
        "shared_kg": 5.0,
        "unrelated_kg": 11.0,
    }
    layers = DeclarationLayers(
        base=LayerRules(
            bindings={
                "shipment_id": [("shipment_id", "direct")],
                "weight_a": [("shared_kg", "direct")],
                "weight_b": [("shared_kg", "direct")],
                "weight_c": [("unrelated_kg", "direct")],
            }
        )
    )
    projection = ("shipment_id", "weight_a", "weight_b", "weight_c")

    r1 = run_single_round(
        round_id=1,
        view="summary",
        layers=layers,
        projection=projection,
        record=record,
        ledger=ledger,
        schema_layer="base",
        name="SharedSource",
    )
    assert r1.output == {
        "shipment_id": "SHP-SHARED",
        "weight_a": 5.0,
        "weight_b": 5.0,
        "weight_c": 11.0,
    }
    shared_r1 = [
        event
        for event in ledger.attempts_for(1)
        if event.source_id == "shared_kg" and event.status == USED
    ]
    assert {event.column for event in shared_r1} == {"weight_a", "weight_b"}

    table = AssociationTable()
    legacy = LegacyViewCache()
    table.add(r1.snapshot)
    for association in r1.snapshot.associations.values():
        legacy.remember(association)

    r2_record = dict(record)
    r2_record["shared_kg"] = 7.0
    r2_projection = ("shipment_id", "weight_b", "weight_c")

    r2 = run_single_round(
        round_id=2,
        view="summary",
        layers=layers,
        projection=r2_projection,
        record=r2_record,
        ledger=ledger,
        schema_layer="base",
        name="SharedSource",
    )
    table.add(r2.snapshot)
    for association in r2.snapshot.associations.values():
        legacy.remember(association)

    assert set(r2.output) == {"shipment_id", "weight_b", "weight_c"}
    assert "weight_a" not in r2.output
    assert r2.output["weight_b"] == 7.0
    assert r2.output["weight_c"] == 11.0
    assert r2_record["shared_kg"] == 7.0

    shared_r2 = [
        event
        for event in ledger.attempts_for(2)
        if event.source_id == "shared_kg" and event.status == USED
    ]
    assert {event.column for event in shared_r2} == {"weight_b"}

    latest = table.latest_snapshot()
    assert "weight_a" not in latest.associations
    surviving = latest.associations["weight_b"]
    assert surviving.source_id == "shared_kg"
    assert surviving.display_value == 7.0

    history_a, snapshot_a = table.find_history("weight_a")
    assert history_a is not None
    assert snapshot_a is not None
    assert history_a.round_id == 1
    assert history_a.source_id == "shared_kg"

    stale_a = legacy.lookup("summary", "weight_a")
    assert stale_a is not None
    assert stale_a.round_id == 1
    assert stale_a.source_id == "shared_kg"
    assert "weight_a" not in latest.associations


# ---------------------------------------------------------------------------
# 规模验收：10_000 件 x 200 原栏，四轮 x 6 栏，调用预算 + 内存门槛
# ---------------------------------------------------------------------------

SCALE_COLUMNS = tuple(f"col_{index}" for index in range(8))


def scale_source_value(record_index: int, source_index: int) -> Any:
    """确定性的 200 原栏取值；``src_199`` 故意为缺失内层测量。"""
    if source_index == N_SOURCE_COLUMNS - 1:
        return None
    return (
        float((source_index * 37 + record_index * 7) % 101)
        + (source_index % 10) / 1000.0
    )


def scale_records() -> Any:
    """流式生成一万件、每件 200 个原栏的记录（不一次性物化）。"""
    for record_index in range(N_RECORDS):
        yield {
            key: scale_source_value(record_index, source_index)
            for source_index, key in enumerate(SOURCE_IDS)
        }


@dataclass(frozen=True)
class ScaleRoundPlan:
    round_id: int
    view: str
    schema_layer: str
    projection: tuple[str, ...]
    base_bindings: dict[str, CandidateChain]
    detail_bindings: dict[str, CandidateChain]


def _default_base_bindings() -> dict[str, CandidateChain]:
    return {
        column: ((f"src_{index:03d}", "direct"),)
        for index, column in enumerate(SCALE_COLUMNS)
    }


def build_scale_plan() -> tuple[ScaleRoundPlan, ...]:
    default_base = _default_base_bindings()
    fallback_chain: CandidateChain = (
        ("src_199", "gkg"),
        ("src_198", "direct"),
    )
    return (
        ScaleRoundPlan(
            round_id=1,
            view="scale",
            schema_layer="base",
            projection=("col_0", "col_1", "col_2", "col_3", "col_4", "col_5"),
            base_bindings=dict(default_base),
            detail_bindings={},
        ),
        ScaleRoundPlan(
            round_id=2,
            view="scale",
            schema_layer="detail",
            projection=("col_0", "col_1", "col_2", "col_3", "col_6", "col_7"),
            base_bindings=dict(default_base),
            detail_bindings={
                "col_1": (("src_010", "gkg"),),
                "col_2": fallback_chain,
            },
        ),
        ScaleRoundPlan(
            round_id=3,
            view="scale",
            schema_layer="detail",
            projection=("col_0", "col_1", "col_2", "col_3", "col_4", "col_6"),
            base_bindings={
                **default_base,
                "col_3": (("src_020", "direct"),),
            },
            detail_bindings={
                "col_1": (("src_011", "gkg"),),
                "col_2": fallback_chain,
            },
        ),
        ScaleRoundPlan(
            round_id=4,
            view="scale",
            schema_layer="detail",
            projection=("col_0", "col_1", "col_2", "col_3", "col_5", "col_7"),
            base_bindings={
                **default_base,
                "col_4": (("src_021", "direct"),),
            },
            detail_bindings={
                "col_2": fallback_chain,
                "col_7": (("src_012", "gkg"),),
            },
        ),
    )


def _canonical_bindings(bindings: dict[str, CandidateChain]) -> str:
    return json.dumps(
        {
            column: [list(candidate) for candidate in chain]
            for column, chain in bindings.items()
        },
        sort_keys=True,
    )


def rules_signature(plan_round: ScaleRoundPlan) -> str:
    return (
        _canonical_bindings(plan_round.base_bindings)
        + "|"
        + _canonical_bindings(plan_round.detail_bindings)
    )


def projection_signature(plan_round: ScaleRoundPlan) -> str:
    return json.dumps(plan_round.projection)


def simultaneous_change_rounds(plan: tuple[ScaleRoundPlan, ...]) -> list[int]:
    rule_signatures = [rules_signature(item) for item in plan]
    projection_signatures = [projection_signature(item) for item in plan]
    return [
        plan[index].round_id
        for index in range(1, len(plan))
        if rule_signatures[index] != rule_signatures[index - 1]
        and projection_signatures[index] != projection_signatures[index - 1]
    ]


def plan_chain_for(plan_round: ScaleRoundPlan, column: str) -> CandidateChain:
    if plan_round.schema_layer == "detail" and column in plan_round.detail_bindings:
        return plan_round.detail_bindings[column]
    return plan_round.base_bindings[column]


def oracle_resolve_chain(
    chain: CandidateChain,
    record_index: int,
) -> tuple[Any, str, list[tuple[str, str]]]:
    """与 ProvenanceWeightField 同语义的独立期望值计算（复用真实换算函数）。"""

    outcomes: list[tuple[str, str]] = []
    for source_id, kind in chain:
        source_index = int(source_id.rsplit("_", 1)[1])
        raw = scale_source_value(record_index, source_index)
        try:
            outcome, resolved = resolve_candidate_outcome(kind, raw)
        except (ValueError, TypeError):
            outcomes.append((source_id, FAILED))
            continue
        if outcome == "rejected":
            outcomes.append((source_id, READ_REJECTED))
            continue
        outcomes.append((source_id, USED))
        return resolved, source_id, outcomes
    raise AssertionError("candidate chain exhausted without a used source")


def verify_scale_round(
    plan_round: ScaleRoundPlan,
    rows: list[dict[str, Any]],
) -> tuple[dict[tuple[Any, ...], int], int]:
    expected_counts: dict[tuple[Any, ...], int] = {}
    checked_cells = 0
    assert len(rows) == N_RECORDS
    for record_index, row in enumerate(rows):
        assert set(row.keys()) == set(plan_round.projection)
        for column in plan_round.projection:
            chain = plan_chain_for(plan_round, column)
            expected_value, used_source, outcomes = oracle_resolve_chain(
                chain, record_index
            )
            actual = row[column]
            assert actual == pytest.approx(expected_value, abs=1e-9), (
                f"round {plan_round.round_id} {column} record {record_index}: "
                f"actual {actual!r} expected {expected_value!r} used={used_source}"
            )
            for source_id, status in outcomes:
                key = (plan_round.round_id, plan_round.view, column, source_id, status)
                expected_counts[key] = expected_counts.get(key, 0) + 1
            checked_cells += 1
    return expected_counts, checked_cells


@dataclass
class ScaleAcceptanceResult:
    plan: tuple[ScaleRoundPlan, ...]
    simultaneous_rounds: list[int]
    actual_dump_calls: int
    baseline_dump_calls: int
    verified_cells: int
    ledger_counts_exact: bool
    ledger_count_mismatch: dict[str, Any]
    rss_before_mib: float
    rss_after_mib: float
    rss_delta_mib: float
    metrics: dict[str, Any]


def run_scale_acceptance() -> ScaleAcceptanceResult:
    plan = build_scale_plan()
    simultaneous = simultaneous_change_rounds(plan)
    assert simultaneous, "四轮中至少一轮必须同时变化继承规则与投影"

    baseline_ledger = ProvenanceLedger(detailed=False)
    with DumpCallCounter() as baseline_counter:
        for round_id in range(1, N_ROUNDS + 1):
            for source_id in SOURCE_IDS:
                candidate_field = ProvenanceWeightField(
                    baseline_ledger,
                    round_id=round_id,
                    view="candidate",
                    column="candidate",
                    candidates=[(source_id, "direct")],
                )
                candidate_schema = Schema.from_dict(
                    {"candidate": candidate_field},
                    name=f"PerCandidateR{round_id}S{source_id}",
                )
                candidate_schema().dump({source_id: 1})
    baseline_calls = baseline_counter.calls
    assert baseline_calls == N_SOURCE_COLUMNS * N_ROUNDS

    gc.collect()
    rss_before = current_rss_bytes()

    ledger = ProvenanceLedger(detailed=False)
    expected_total_counts: dict[tuple[Any, ...], int] = {}
    verified_cells = 0
    with DumpCallCounter() as actual_counter:
        for plan_round in plan:
            layers = DeclarationLayers(
                base=LayerRules(
                    bindings={
                        column: list(chain)
                        for column, chain in plan_round.base_bindings.items()
                    }
                ),
                detail=LayerRules(
                    bindings={
                        column: list(chain)
                        for column, chain in plan_round.detail_bindings.items()
                    }
                ),
            )
            base_schema, detail_schema = make_provenance_schema(
                layers,
                ledger,
                round_id=plan_round.round_id,
                view=plan_round.view,
                name=f"ScaleR{plan_round.round_id}",
            )
            schema_class = (
                detail_schema if plan_round.schema_layer == "detail" else base_schema
            )
            schema = schema_class(only=list(plan_round.projection))
            rows = schema.dump(scale_records(), many=True)
            expected_counts, round_cells = verify_scale_round(plan_round, rows)
            for key, count in expected_counts.items():
                expected_total_counts[key] = expected_total_counts.get(key, 0) + count
            verified_cells += round_cells
            del rows

    actual_calls = actual_counter.calls
    gc.collect()
    rss_after = current_rss_bytes()
    rss_delta = rss_after - rss_before

    ledger_counts_exact = dict(ledger.counts) == expected_total_counts
    mismatch: dict[str, Any] = {}
    if not ledger_counts_exact:
        mismatch = {
            "ledger_only": {
                str(k): v
                for k, v in ledger.counts.items()
                if k not in expected_total_counts
            },
            "expected_only": {
                str(k): v
                for k, v in expected_total_counts.items()
                if k not in ledger.counts
            },
            "differing": {
                str(k): {
                    "ledger": ledger.counts.get(k),
                    "expected": expected_total_counts.get(k),
                }
                for k in set(ledger.counts) | set(expected_total_counts)
                if ledger.counts.get(k) != expected_total_counts.get(k)
            },
        }

    metrics = {
        "records": N_RECORDS,
        "source_columns_per_record": N_SOURCE_COLUMNS,
        "exported_columns_per_round": EXPORT_COLUMNS_PER_ROUND,
        "rounds": N_ROUNDS,
        "projections": [list(item.projection) for item in plan],
        "simultaneous_rule_and_projection_change_rounds": simultaneous,
        "actual_batched_dump_calls": actual_calls,
        "per_candidate_separate_regression_calls": baseline_calls,
        "call_ratio_baseline_over_actual": baseline_calls / actual_calls
        if actual_calls
        else None,
        "call_budget_required": f"actual < baseline / {CALL_RATIO_DIVISOR}",
        "verified_cells": verified_cells,
        "ledger_counts_exact": ledger_counts_exact,
        "rss_before_mib": round(rss_before / 1024**2, 3),
        "rss_after_mib": round(rss_after / 1024**2, 3),
        "rss_delta_mib": round(rss_delta / 1024**2, 3),
        "memory_limit_mib": MEMORY_LIMIT_MIB,
    }
    return ScaleAcceptanceResult(
        plan=plan,
        simultaneous_rounds=simultaneous,
        actual_dump_calls=actual_calls,
        baseline_dump_calls=baseline_calls,
        verified_cells=verified_cells,
        ledger_counts_exact=ledger_counts_exact,
        ledger_count_mismatch=mismatch,
        rss_before_mib=rss_before / 1024**2,
        rss_after_mib=rss_after / 1024**2,
        rss_delta_mib=rss_delta / 1024**2,
        metrics=metrics,
    )


def test_four_round_schedule_has_at_least_one_simultaneous_change() -> None:
    plan = build_scale_plan()
    assert len(plan) == N_ROUNDS
    assert all(len(item.projection) == EXPORT_COLUMNS_PER_ROUND for item in plan)
    projections = [item.projection for item in plan]
    assert len(set(projections)) == N_ROUNDS
    assert simultaneous_change_rounds(plan)


def test_scale_acceptance_records_calls_ratio_and_memory_budget(
    tmp_path: Any,
) -> None:
    result = run_scale_acceptance()
    (tmp_path / "shipment_scale_metrics.json").write_text(
        json.dumps(result.metrics, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    assert result.verified_cells == N_RECORDS * EXPORT_COLUMNS_PER_ROUND * N_ROUNDS
    assert result.ledger_counts_exact, json.dumps(
        result.ledger_count_mismatch, ensure_ascii=False, indent=2
    )

    assert result.actual_dump_calls == N_ROUNDS
    assert result.baseline_dump_calls == N_SOURCE_COLUMNS * N_ROUNDS
    assert (
        result.actual_dump_calls < result.baseline_dump_calls // CALL_RATIO_DIVISOR
    ), (
        f"dump 调用预算失败：批量 {result.actual_dump_calls} 次，"
        f"逐候选 {result.baseline_dump_calls} 次，"
        f"要求批量 < 逐候选/{CALL_RATIO_DIVISOR} = "
        f"{result.baseline_dump_calls // CALL_RATIO_DIVISOR}"
    )

    assert result.simultaneous_rounds, "连续四轮中至少一轮须同时变化继承规则与投影"

    assert result.rss_delta_mib < MEMORY_LIMIT_MIB, (
        f"常驻内存增量 {result.rss_delta_mib:.2f} MiB 超过上限 {MEMORY_LIMIT_MIB} MiB "
        f"(before={result.rss_before_mib:.2f}, after={result.rss_after_mib:.2f})"
    )
