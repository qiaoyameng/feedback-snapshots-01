"""纯函数班别归属与报表重算。

口径约定（题面硬性规则）：

1. 班别区间一律为半开区间 ``[start_utc, end_utc)``，
   恰好落在截止时刻的来件属于**后一个班**；
2. 跨夏令时回拨时，墙钟相同的两份工单按各自明确偏移换算 UTC 后排序，
   不得按墙钟字符串或显示名合并；
3. 一次重算只处理一个工位的已确认事件与该口径下的班窗，
   其他工位不参与、不产生记录。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional, Sequence


@dataclass(frozen=True)
class Window:
    """一个实际班窗（UTC 半开区间）。"""

    window_id: str
    station_code: str
    shift_no: str
    label: str
    start_epoch: int
    end_epoch: int
    basis: str = "BASE"  # BASE / CORRECTED
    correction_id: Optional[str] = None

    def contains(self, epoch: int) -> bool:
        return self.start_epoch <= epoch < self.end_epoch


@dataclass(frozen=True)
class Event:
    """一条原事件（对应旧报表的“原事件号”行，件数为其数量）。"""

    event_id: str
    station_code: str
    event_no: str
    qty: int
    wall_time: str
    offset_minutes: Optional[int]
    utc_epoch: Optional[int]
    status: str = "CONFIRMED"  # CONFIRMED / PENDING
    note: str = ""


@dataclass(frozen=True)
class Line:
    """重算产生的一行班报明细，始终回指原事件与班窗。"""

    station_code: str
    shift_no: str
    shift_label: str
    event_id: str
    event_no: str
    qty: int
    utc_epoch: int
    window_id: str
    basis: str
    correction_id: Optional[str]

    def four_columns(self) -> tuple[str, str, str, int]:
        """旧四列口径：工位、原班号、原事件号、件数。"""
        return (self.station_code, self.shift_no, self.event_no, self.qty)


def assign_window(epoch: int, windows: Sequence[Window]) -> Optional[Window]:
    """把一个 UTC 时刻归入唯一班窗；落在截止点（end）归后班由半开区间保证。"""
    matches = [w for w in windows if w.contains(epoch)]
    if not matches:
        return None
    if len(matches) > 1:
        ids = ", ".join(w.window_id for w in matches)
        raise ValueError(f"时刻 {epoch} 同时落入多个班窗: {ids}")
    return matches[0]


def utc_sorted(events: Iterable[Event]) -> list[Event]:
    """按 UTC  instant 排序；缺偏移事件不得参与已签排序。"""
    confirmed = [e for e in events if e.utc_epoch is not None]
    missing = [e for e in events if e.utc_epoch is None]
    return sorted(confirmed, key=lambda e: (e.utc_epoch, e.event_id)) + missing


def recompute_station(
    station_code: str,
    windows: Sequence[Window],
    events: Sequence[Event],
    *,
    include_pending: bool = False,
) -> list[Line]:
    """按给定口径重算单个工位的班报明细。

    - 只取 ``station_code`` 的班窗与事件（工位隔离）；
    - 默认只算 ``CONFIRMED`` 且有 UTC 的事件，缺偏移来件留待核；
    - 每个原事件独立成行，即使两件同 UTC、同墙钟也绝不合并。
    """
    station_windows = [w for w in windows if w.station_code == station_code]
    station_events = [e for e in events if e.station_code == station_code]

    lines: list[Line] = []
    for event in station_events:
        if event.status != "CONFIRMED" or event.utc_epoch is None:
            if include_pending and event.utc_epoch is not None:
                pass
            else:
                continue
        window = assign_window(event.utc_epoch, station_windows)  # type: ignore[arg-type]
        if window is None:
            raise ValueError(
                f"事件 {event.event_id} 的 UTC {event.utc_epoch} "
                f"在工位 {station_code} 的当前口径中无班可归"
            )
        lines.append(
            Line(
                station_code=station_code,
                shift_no=window.shift_no,
                shift_label=window.label,
                event_id=event.event_id,
                event_no=event.event_no,
                qty=event.qty,
                utc_epoch=event.utc_epoch,  # type: ignore[arg-type]
                window_id=window.window_id,
                basis=window.basis,
                correction_id=window.correction_id,
            )
        )

    lines.sort(key=lambda line: (line.utc_epoch, line.event_id))
    return lines


def totals_by_shift(lines: Sequence[Line]) -> dict[str, int]:
    totals: dict[str, int] = {}
    for line in lines:
        totals[line.shift_no] = totals.get(line.shift_no, 0) + line.qty
    return totals
