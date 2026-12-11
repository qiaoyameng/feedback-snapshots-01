"""Domain types for the two-day crew daily settlement report.

The settlement story is intentionally small (teams ``A``/``B``/``C``/``D`` and
work orders such as ``17``), but the rules encoded here are the ones the report
and the paginated work-order feed share:

* work-order deliveries are deduplicated into canonical facts
  (a redelivered inbound message counts once);
* only the fixed two-day window is ever read;
* a team with confirmed scope and zero attendance is ``confirmed_zero``;
* a team whose inclusion is unconfirmed is ``pending_review`` and its
  attendance is unknown (never silently reported as zero).
"""

from __future__ import annotations

import dataclasses
import enum
from typing import Any, Dict, List, Optional, Tuple


TOTAL_MARKER = "__TOTAL__"
PENDING_TEAM_CODE = "D"
CONFIRMED_ZERO_TEAM_CODE = "C"


class TeamStatus(str, enum.Enum):
    """Lifecycle state of a team inside one settlement round."""

    CONFIRMED = "confirmed"
    CONFIRMED_ZERO = "confirmed_zero"
    PENDING_REVIEW = "pending_review"
    EXCLUDED = "excluded"

    @property
    def label(self) -> str:
        return {
            TeamStatus.CONFIRMED: "正式纳入",
            TeamStatus.CONFIRMED_ZERO: "确认零",
            TeamStatus.PENDING_REVIEW: "覆盖待核",
            TeamStatus.EXCLUDED: "不纳入",
        }[self]


@dataclasses.dataclass
class WorkOrderFact:
    """One deduplicated work-order fact inside the settlement window."""

    rid: int
    order_no: str
    team_code: str
    occurred_at: str
    delivery_key: Optional[str] = None

    @property
    def id(self) -> int:
        return self.rid

    @property
    def work_order_no(self) -> str:
        return self.order_no

    @property
    def work_order_number(self) -> str:
        return self.order_no

    @property
    def team(self) -> str:
        return self.team_code

    @property
    def group(self) -> str:
        return self.team_code

    @property
    def timestamp(self) -> str:
        return self.occurred_at

    @property
    def event_ts(self) -> str:
        return self.occurred_at

    def cursor_tuple(self) -> Tuple[str, str, int]:
        return (self.order_no, self.occurred_at, self.rid)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "rid": self.rid,
            "id": self.rid,
            "order_no": self.order_no,
            "work_order_no": self.order_no,
            "work_order_number": self.order_no,
            "team_code": self.team_code,
            "team": self.team_code,
            "group": self.team_code,
            "occurred_at": self.occurred_at,
            "timestamp": self.occurred_at,
            "event_ts": self.occurred_at,
            "delivery_key": self.delivery_key,
        }

    def __getitem__(self, key: str) -> Any:
        mapping = self.to_dict()
        if key in mapping:
            return mapping[key]
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)


@dataclasses.dataclass
class Cursor:
    """Stable composite keyset cursor ``(order_no, occurred_at, rid)``.

    Work-order number is the pagination axis (the old UI paginated by it with
    page size 1), but it is not unique across crews: teams A and B both have
    number ``17`` and the same timestamp.  The timestamp and the trailing
    unique ``rid`` tie-breaker make the order total, so both ``17`` rows are
    visited exactly once.
    """

    occurred_at: str
    order_no: str
    rid: int

    def to_tuple(self) -> Tuple[str, str, int]:
        return (self.order_no, self.occurred_at, self.rid)

    def encode(self) -> str:
        import base64
        import json

        payload = json.dumps(
            {"ts": self.occurred_at, "no": self.order_no, "rid": self.rid},
            separators=(",", ":"),
        )
        return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")

    @classmethod
    def decode(cls, token: str) -> "Cursor":
        import base64
        import json

        raw = token.strip()
        try:
            payload = json.loads(base64.urlsafe_b64decode(raw.encode("ascii")))
            return cls(
                occurred_at=payload["ts"],
                order_no=payload["no"],
                rid=int(payload["rid"]),
            )
        except Exception:
            payload = json.loads(raw)
            return cls(
                occurred_at=payload.get("occurred_at", payload.get("ts")),
                order_no=payload.get("order_no", payload.get("no")),
                rid=int(payload.get("rid", payload.get("id"))),
            )

    @classmethod
    def from_value(cls, value: Any) -> Optional["Cursor"]:
        if value is None or isinstance(value, Cursor):
            return value
        if isinstance(value, str):
            if not value:
                return None
            return cls.decode(value)
        if isinstance(value, dict):
            return cls(
                occurred_at=value.get("occurred_at", value.get("ts")),
                order_no=value.get(
                    "order_no", value.get("no", value.get("work_order_no"))
                ),
                rid=int(value.get("rid", value.get("id"))),
            )
        if isinstance(value, (tuple, list)) and len(value) == 3:
            return cls(str(value[0]), str(value[1]), int(value[2]))
        raise TypeError(f"Unsupported cursor value: {value!r}")


@dataclasses.dataclass
class OrderSummary:
    """Per-team canonical order counts plus the snapshot watermark."""

    per_team: Dict[str, int]
    total_orders: int
    snapshot_max_rid: int

    def count_for(self, team_code: str) -> int:
        return self.per_team.get(team_code, 0)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "per_team": dict(self.per_team),
            "team_counts": dict(self.per_team),
            "total_orders": self.total_orders,
            "total": self.total_orders,
            "snapshot_max_rid": self.snapshot_max_rid,
            "snapshot_id": self.snapshot_max_rid,
        }


@dataclasses.dataclass
class Page:
    """One page of work-order facts."""

    items: List[WorkOrderFact]
    page_index: int
    page_size: int
    cursor: Optional[Cursor]
    has_next: bool
    snapshot_max_rid: int
    summary: Optional[OrderSummary] = None
    query_count: int = 0

    @property
    def next_cursor(self) -> Optional[str]:
        return self.cursor.encode() if self.has_next and self.cursor else None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "items": [item.to_dict() for item in self.items],
            "rows": [item.to_dict() for item in self.items],
            "page_index": self.page_index,
            "page": self.page_index + 1,
            "page_size": self.page_size,
            "cursor": self.cursor.encode() if self.cursor else None,
            "next_cursor": self.next_cursor,
            "has_next": self.has_next,
            "snapshot_max_rid": self.snapshot_max_rid,
            "summary": self.summary.to_dict() if self.summary else None,
            "query_count": self.query_count,
        }

    def __getitem__(self, key: str) -> Any:
        data = self.to_dict()
        if key in data:
            return data[key]
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)


@dataclasses.dataclass
class TeamSettlement:
    """Settlement facts and status for one crew/team."""

    code: str
    order_count: int = 0
    attendance_count: Optional[int] = None
    status: TeamStatus = TeamStatus.CONFIRMED
    coverage: bool = False
    coverage_status: Optional[str] = None
    name: Optional[str] = None
    scope_status: Optional[str] = None
    pending_order_count: int = 0
    note: Optional[str] = None

    @property
    def team(self) -> str:
        return self.code

    @property
    def group(self) -> str:
        return self.code

    @property
    def team_code(self) -> str:
        return self.code

    @property
    def orders(self) -> int:
        return self.order_count

    @property
    def work_order_count(self) -> int:
        return self.order_count

    @property
    def attendance(self) -> Optional[int]:
        return self.attendance_count

    @property
    def present_count(self) -> Optional[int]:
        return self.attendance_count

    @property
    def is_confirmed_zero(self) -> bool:
        return self.status is TeamStatus.CONFIRMED_ZERO

    @property
    def is_pending(self) -> bool:
        return self.status is TeamStatus.PENDING_REVIEW

    @property
    def pending_review(self) -> bool:
        return self.status is TeamStatus.PENDING_REVIEW

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "team_code": self.code,
            "team": self.code,
            "group": self.code,
            "name": self.name,
            "order_count": self.order_count,
            "orders": self.order_count,
            "work_order_count": self.order_count,
            "attendance_count": self.attendance_count,
            "attendance": self.attendance_count,
            "present_count": self.attendance_count,
            "status": self.status.value
            if isinstance(self.status, TeamStatus)
            else self.status,
            "state": self.status.value
            if isinstance(self.status, TeamStatus)
            else self.status,
            "status_label": self.status.label
            if isinstance(self.status, TeamStatus)
            else None,
            "coverage": self.coverage,
            "covered": self.coverage,
            "coverage_status": self.coverage_status,
            "scope_status": self.scope_status,
            "pending": self.is_pending,
            "pending_review": self.is_pending,
            "confirmed_zero": self.is_confirmed_zero,
            "pending_order_count": self.pending_order_count,
            "note": self.note,
        }

    def __getitem__(self, key: str) -> Any:
        data = self.to_dict()
        if key in data:
            return data[key]
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)


@dataclasses.dataclass
class SettlementReport:
    """The complete two-day formal settlement for the sampled materials."""

    window_start: str
    window_end: str
    teams: List[TeamSettlement]
    total_orders: int
    total_attendance: Optional[int]
    confirmed_zero_codes: List[str]
    pending_review_codes: List[str]
    snapshot_max_rid: int = 0
    generated_at: Optional[str] = None
    source: str = "databases.settlement"

    def team(self, code: str) -> Optional[TeamSettlement]:
        for team in self.teams:
            if team.code == code:
                return team
        return None

    @property
    def groups(self) -> List[TeamSettlement]:
        return self.teams

    @property
    def rows(self) -> List[TeamSettlement]:
        return self.teams

    @property
    def summary(self) -> Dict[str, Any]:
        return {
            "window_start": self.window_start,
            "window_end": self.window_end,
            "total_orders": self.total_orders,
            "orders_total": self.total_orders,
            "total_attendance": self.total_attendance,
            "attendance_total": self.total_attendance,
            "confirmed_zero": list(self.confirmed_zero_codes),
            "confirmed_zero_teams": list(self.confirmed_zero_codes),
            "pending_review": list(self.pending_review_codes),
            "pending_review_teams": list(self.pending_review_codes),
            "snapshot_max_rid": self.snapshot_max_rid,
        }

    def totals(self) -> Dict[str, Any]:
        return self.summary

    def to_dict(self) -> Dict[str, Any]:
        return {
            "window_start": self.window_start,
            "window_end": self.window_end,
            "window": {"start": self.window_start, "end": self.window_end},
            "teams": [team.to_dict() for team in self.teams],
            "groups": [team.to_dict() for team in self.teams],
            "rows": [team.to_dict() for team in self.teams],
            "total_orders": self.total_orders,
            "orders_total": self.total_orders,
            "total_attendance": self.total_attendance,
            "attendance_total": self.total_attendance,
            "totals": self.summary,
            "summary": self.summary,
            "confirmed_zero": list(self.confirmed_zero_codes),
            "confirmed_zero_teams": list(self.confirmed_zero_codes),
            "pending_review": list(self.pending_review_codes),
            "pending_review_teams": list(self.pending_review_codes),
            "snapshot_max_rid": self.snapshot_max_rid,
            "generated_at": self.generated_at,
            "source": self.source,
        }

    def __getitem__(self, key: str) -> Any:
        data = self.to_dict()
        if key in data:
            return data[key]
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)
