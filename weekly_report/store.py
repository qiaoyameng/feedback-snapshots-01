"""按日期分区的维修台账存储，以及只影响受影响日/周的日报补签。

``PartitionStore`` 同时支持内存模式（测试与样件构造）和 JSON 分区文件模式
（流水线落盘后由补签流程懒加载）。每次 ``load_day`` / ``load_week_rollup``
都会写入 ``access_log``，使“补签不会读开所有无关日期”成为可断言的行为，
而不是口头约定。

补签改期 ``move_ticket`` 的读取集合固定为：
- 原服务日分区（移出工单）；
- 新服务日分区（接入工单）；
- 两个日期共同所属的周滚动表（更新两个日行并重建周汇总）。

其余日期分区与其他周滚动表不会被打开。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .model import (
    Correction,
    DayPartition,
    WeekRollup,
    compute_day_stats,
    iso_week_id,
)


@dataclass
class SignoffResult:
    """一次补签改期的结果与访问审计。"""

    signoff_id: str
    ticket_id: str
    from_date: str
    to_date: str
    week_id: str
    accessed_keys: list[str]
    moved_ticket_id: str

    def to_dict(self) -> dict:
        return {
            "signoff_id": self.signoff_id,
            "ticket_id": self.ticket_id,
            "from_date": self.from_date,
            "to_date": self.to_date,
            "week_id": self.week_id,
            "accessed_keys": list(self.accessed_keys),
            "moved_ticket_id": self.moved_ticket_id,
        }


class PartitionStore:
    """日期分区 + 周滚动表的存储；所有读取经过带审计的入口。"""

    def __init__(self, base_dir: Optional[str | Path] = None) -> None:
        self.base_dir = Path(base_dir) if base_dir else None
        self._memory_days: dict[str, DayPartition] = {}
        self._memory_weeks: dict[str, WeekRollup] = {}
        self.access_log: list[str] = []

    # ----- 种子与持久化 -------------------------------------------------

    def seed_day(self, partition: DayPartition) -> None:
        self._memory_days[partition.day] = partition

    def seed_week_rollup(self, rollup: WeekRollup) -> None:
        self._memory_weeks[rollup.week_id] = rollup

    def persist(self) -> None:
        """把内存中的全部分区与周滚动表写入 JSON 目录（首次落盘 v1 状态）。"""
        if self.base_dir is None:
            raise RuntimeError("内存存储没有 base_dir，无法持久化")
        days_dir = self.base_dir / "partitions"
        weeks_dir = self.base_dir / "weeks"
        days_dir.mkdir(parents=True, exist_ok=True)
        weeks_dir.mkdir(parents=True, exist_ok=True)
        for day, partition in sorted(self._memory_days.items()):
            self._write_json(days_dir / f"{day}.json", partition.to_dict())
        for week_id, rollup in sorted(self._memory_weeks.items()):
            self._write_json(weeks_dir / f"{week_id}.json", rollup.to_dict())

    @staticmethod
    def _write_json(path: Path, payload: dict) -> None:
        tmp_path = path.with_suffix(path.suffix + ".tmp")
        with tmp_path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=False)
            handle.write("\n")
        os.replace(tmp_path, path)

    # ----- 带审计的懒加载入口 -------------------------------------------

    def load_day(self, day: str) -> DayPartition:
        self.access_log.append(f"day:{day}")
        if self.base_dir is not None:
            path = self.base_dir / "partitions" / f"{day}.json"
            with path.open("r", encoding="utf-8") as handle:
                return DayPartition.from_dict(json.load(handle))
        return self._memory_days[day]

    def load_week_rollup(self, week_id: str) -> WeekRollup:
        self.access_log.append(f"week:{week_id}")
        if self.base_dir is not None:
            path = self.base_dir / "weeks" / f"{week_id}.json"
            with path.open("r", encoding="utf-8") as handle:
                return WeekRollup.from_dict(json.load(handle))
        return self._memory_weeks[week_id]

    def save_day(self, partition: DayPartition) -> None:
        if self.base_dir is not None:
            self._write_json(
                self.base_dir / "partitions" / f"{partition.day}.json",
                partition.to_dict(),
            )
        else:
            self._memory_days[partition.day] = partition

    def save_week_rollup(self, rollup: WeekRollup) -> None:
        if self.base_dir is not None:
            self._write_json(
                self.base_dir / "weeks" / f"{rollup.week_id}.json",
                rollup.to_dict(),
            )
        else:
            self._memory_weeks[rollup.week_id] = rollup

    # ----- 全量编译（周报生成，不是补签路径） -----------------------------

    def day_keys(self) -> list[str]:
        if self.base_dir is not None:
            days_dir = self.base_dir / "partitions"
            return sorted(path.stem for path in days_dir.glob("*.json"))
        return sorted(self._memory_days)

    def load_all_days(self) -> list[DayPartition]:
        """周报编译时读取全部分区；不计入补签访问审计。"""
        if self.base_dir is not None:
            result = []
            for day in self.day_keys():
                path = self.base_dir / "partitions" / f"{day}.json"
                with path.open("r", encoding="utf-8") as handle:
                    result.append(DayPartition.from_dict(json.load(handle)))
            return result
        return [self._memory_days[day] for day in sorted(self._memory_days)]


class DateCorrectionSignoff:
    """日报补签服务：把一张工单改期到受批准的新日期。"""

    def __init__(self, store: PartitionStore) -> None:
        self.store = store

    def move_ticket(
        self,
        *,
        ticket_id: str,
        from_date: str,
        to_date: str,
        signoff_id: str,
        approved_at: str,
        reason: str,
    ) -> SignoffResult:
        """执行补签改期并增量刷新日统计与周滚动表。"""
        week_id = iso_week_id(to_date)
        if iso_week_id(from_date) != week_id:
            raise ValueError(
                f"样件补签仅处理同一 ISO 周内的改期：{from_date} -> {to_date}"
            )

        audit_start = len(self.store.access_log)

        source_day = self.store.load_day(from_date)
        target_day = self.store.load_day(to_date)
        week_rollup = self.store.load_week_rollup(week_id)

        ticket_index = next(
            (
                index
                for index, ticket in enumerate(source_day.tickets)
                if ticket.ticket_id == ticket_id
            ),
            None,
        )
        if ticket_index is None:
            raise KeyError(f"原日期 {from_date} 找不到工单 {ticket_id}")

        moved_ticket = source_day.tickets.pop(ticket_index)
        if any(existing.ticket_id == ticket_id for existing in target_day.tickets):
            raise ValueError(f"目标日期 {to_date} 已存在工单 {ticket_id}，拒绝重复")

        moved_ticket.service_date = to_date
        moved_ticket.correction = Correction(
            signoff_id=signoff_id,
            approved_at=approved_at,
            reason=reason,
            from_date=from_date,
            to_date=to_date,
        )
        moved_ticket.note = (
            f"{moved_ticket.note}；补签 {signoff_id}：{from_date} 改至 {to_date}"
            if moved_ticket.note
            else f"补签 {signoff_id}：{from_date} 改至 {to_date}"
        )
        target_day.tickets.append(moved_ticket)

        self.store.save_day(source_day)
        self.store.save_day(target_day)

        week_rollup.update_day_row(compute_day_stats(source_day))
        week_rollup.update_day_row(compute_day_stats(target_day))
        self.store.save_week_rollup(week_rollup)

        return SignoffResult(
            signoff_id=signoff_id,
            ticket_id=ticket_id,
            from_date=from_date,
            to_date=to_date,
            week_id=week_id,
            accessed_keys=list(self.store.access_log[audit_start:]),
            moved_ticket_id=moved_ticket.ticket_id,
        )
