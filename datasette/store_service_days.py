"""
Store service-day ledger and monthly delivery report.

The report is built from service windows rather than from delivery rows, so
a store that operated a service day but received nothing still appears with a
real zero, and a store day closed for its whole operating window is excluded
from the operating denominator.

Temporal rules:

* Every window has explicit start/end instants and a timezone. Its
  ``service_date`` is the local calendar date on which the window opens.
* Receipts are attributed by their actual delivery instant, never their
  upload instant. A late upload therefore returns to the original service
  day; an instant outside every window is retained as ``outside_window``.
* Local times use ``zoneinfo``. For an ambiguous local time (a clock fallback)
  an explicit UTC offset or ``fold`` wins. A receipt keeps its displayed local
  time, UTC offset, UTC instant and physical original identity separately.
* A resent signed receipt points back to the same physical original.
  Completion is counted per promised ticket, so resends cannot inflate it.
* Only tickets promised in an effective part of a valid window count towards
  the target. A day meets its target only when all of those tickets have an
  actually completed receipt.

The module has no third-party dependencies. It works against a plain
``sqlite3`` connection and through the ``/-/store-service-days`` Datasette
routes registered at the bottom of the file.
"""

from __future__ import annotations

import datetime
import json
import re
import sqlite3
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

UTC = datetime.timezone.utc
MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
OFFSET_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS store_service_stores (
    store_id TEXT PRIMARY KEY,
    name TEXT,
    timezone TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS store_service_windows (
    window_id TEXT PRIMARY KEY,
    store_id TEXT NOT NULL,
    opens_at TEXT NOT NULL,
    closes_at TEXT NOT NULL,
    service_date TEXT NOT NULL,
    timezone TEXT,
    label TEXT
);

CREATE TABLE IF NOT EXISTS store_service_closures (
    closure_id TEXT PRIMARY KEY,
    store_id TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL,
    approved INTEGER NOT NULL DEFAULT 1,
    approved_at TEXT,
    reason TEXT,
    extends_closure_id TEXT
);

CREATE TABLE IF NOT EXISTS store_service_tickets (
    ticket_id TEXT PRIMARY KEY,
    store_id TEXT NOT NULL,
    window_id TEXT,
    service_date TEXT,
    ticket_no TEXT,
    promised_at TEXT,
    required INTEGER NOT NULL DEFAULT 1,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS store_service_receipts (
    receipt_id TEXT PRIMARY KEY,
    original_receipt_id TEXT,
    store_id TEXT NOT NULL,
    window_id TEXT,
    ticket_no TEXT,
    occurred_at TEXT NOT NULL,
    display_time TEXT,
    utc_offset TEXT,
    fold INTEGER,
    uploaded_at TEXT,
    completed INTEGER,
    status TEXT
);

CREATE TABLE IF NOT EXISTS store_service_reports (
    report_id INTEGER PRIMARY KEY AUTOINCREMENT,
    month TEXT NOT NULL,
    revision INTEGER NOT NULL,
    issued_at TEXT NOT NULL,
    as_of TEXT,
    supersedes_report_id INTEGER,
    store_filter TEXT,
    report_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(month, revision)
);

CREATE TABLE IF NOT EXISTS store_service_report_days (
    report_id INTEGER NOT NULL,
    store_id TEXT NOT NULL,
    service_date TEXT NOT NULL,
    operating INTEGER NOT NULL,
    status TEXT NOT NULL,
    required_tickets INTEGER NOT NULL,
    completed_tickets INTEGER NOT NULL,
    met INTEGER NOT NULL,
    window_ids TEXT,
    PRIMARY KEY (report_id, store_id, service_date)
);
"""


def _first(row, *keys, default=None):
    for key in keys:
        if key in row and row[key] is not None:
            return row[key]
    return default


def _as_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() not in (
        "",
        "0",
        "false",
        "no",
        "off",
        "pending",
        "rejected",
        "denied",
        "cancelled",
        "canceled",
        "void",
    )


def _as_text(value):
    if value is None:
        return None
    return str(value)


def _parse_offset(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime.timedelta):
        return value
    if isinstance(value, (int, float)):
        return datetime.timedelta(minutes=float(value))
    text = str(value).strip()
    if text.upper() == "Z":
        return datetime.timedelta(0)
    sign = 1
    if text.startswith(("+", "-")):
        sign = -1 if text[0] == "-" else 1
        text = text[1:]
    text = text.replace("UTC", "").replace("GMT", "").strip()
    match = OFFSET_RE.match(text)
    if match:
        return datetime.timedelta(hours=sign * int(match.group(1)), minutes=sign * int(match.group(2)))
    if text.isdigit():
        return datetime.timedelta(hours=sign * int(text))
    raise ValueError(f"Invalid UTC offset: {value!r}")


def _zone(value):
    if value in (None, ""):
        return UTC
    if isinstance(value, datetime.tzinfo):
        return value
    text = str(value).strip()
    if text.upper() in ("UTC", "Z", "GMT"):
        return UTC
    try:
        return ZoneInfo(text)
    except Exception as exc:
        raise ValueError(f"Unknown timezone: {value!r}") from exc


def _parse_date(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime.date) and not isinstance(value, datetime.datetime):
        return value
    if isinstance(value, datetime.datetime):
        return value.date()
    text = str(value).strip()
    try:
        return datetime.date.fromisoformat(text[:10])
    except ValueError as exc:
        raise ValueError(f"Invalid date: {value!r}") from exc


def _parse_datetime(value, *, tz=None, offset=None, fold=None, date_hint=None):
    """Return an aware datetime in UTC.

    Explicit offsets win over the named zone. Naive values are localised with
    ``tz`` (or the offset) and respect ``fold`` when the wall clock repeats.
    """
    if value is None or value == "":
        raise ValueError("A timestamp is required")
    if isinstance(value, str) and value.strip().lower() in ("now", "current"):
        return datetime.datetime.now(UTC)
    if isinstance(value, datetime.datetime):
        parsed = value
    elif isinstance(value, datetime.date):
        parsed = datetime.datetime.combine(value, datetime.time())
    else:
        text = str(value).strip().replace(" ", "T", 1)
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        date_part = text[:10]
        if date_hint is not None and date_part and not date_part[0].isdigit():
            text = f"{date_hint.isoformat()}T{text}"
        try:
            parsed = datetime.datetime.fromisoformat(text)
        except ValueError:
            # Time-only value, for example "01:30"
            if date_hint is not None:
                try:
                    parsed = datetime.datetime.combine(date_hint, datetime.time.fromisoformat(text))
                except ValueError as exc:
                    raise ValueError(f"Invalid timestamp: {value!r}") from exc
            else:
                raise ValueError(f"Invalid timestamp: {value!r}")
    if parsed.tzinfo is not None:
        return parsed.astimezone(UTC)

    offset_value = _parse_offset(offset)
    if offset_value is not None:
        # An explicit offset identifies the physical instant unambiguously.
        return parsed.replace(tzinfo=datetime.timezone(offset_value)).astimezone(UTC)

    zone = _zone(tz)
    if fold is not None:
        parsed = parsed.replace(fold=int(fold) != 0)
    return parsed.replace(tzinfo=zone).astimezone(UTC)


def _local(value, tz):
    if value is None:
        return None
    return value.astimezone(_zone(tz))


def _iso(value):
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return str(value)


def _local_iso(value, tz):
    local = _local(value, tz)
    if local is None:
        return None
    return local.isoformat()


def _offset_text(value):
    if value is None:
        return None
    minutes = int(value.total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    minutes = abs(minutes)
    return f"{sign}{minutes // 60:02d}:{minutes % 60:02d}"


def _local_offset(value, tz):
    return _offset_text(_local(value, tz).utcoffset())


def _month_bounds(month):
    match = MONTH_RE.match(str(month))
    if not match:
        raise ValueError(f"Month must be YYYY-MM, not {month!r}")
    year, month_number = map(int, match.groups())
    if not 1 <= month_number <= 12:
        raise ValueError(f"Invalid month: {month!r}")
    first = datetime.date(year, month_number, 1)
    if month_number == 12:
        last = datetime.date(year + 1, 1, 1)
    else:
        last = datetime.date(year, month_number + 1, 1)
    return first, last


def _local_day_bounds(day, tz):
    zone = _zone(tz)
    start = datetime.datetime.combine(day, datetime.time.min, tzinfo=zone)
    next_day = day + datetime.timedelta(days=1)
    end = datetime.datetime.combine(next_day, datetime.time.min, tzinfo=zone)
    return start.astimezone(UTC), end.astimezone(UTC)


def _overlaps(start, end, other_start, other_end):
    return start < other_end and other_start < end


def _covers(intervals, start, end):
    """True if the merged intervals cover [start, end) without gaps."""
    if start >= end:
        return True
    points = sorted(intervals)
    cursor = start
    for interval_start, interval_end in points:
        if interval_end <= cursor:
            continue
        if interval_start > cursor:
            return False
        cursor = max(cursor, interval_end)
        if cursor >= end:
            return True
    return cursor >= end


def _merge_intervals(intervals):
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


@dataclass(frozen=True)
class Store:
    store_id: str
    name: str
    timezone: str
    policy: dict = field(default_factory=dict, compare=False)


@dataclass(frozen=True)
class Window:
    window_id: str
    store_id: str
    opens_at: datetime.datetime
    closes_at: datetime.datetime
    service_date: datetime.date
    timezone: str
    label: str | None = None

    @property
    def opens_local(self):
        return _local_iso(self.opens_at, self.timezone)

    @property
    def closes_local(self):
        return _local_iso(self.closes_at, self.timezone)


@dataclass(frozen=True)
class Closure:
    closure_id: str
    store_id: str
    starts_at: datetime.datetime
    ends_at: datetime.datetime
    approved: bool = True
    approved_at: datetime.datetime | None = None
    reason: str | None = None
    extends_closure_id: str | None = None


@dataclass(frozen=True)
class Ticket:
    ticket_id: str
    store_id: str
    window_id: str | None
    service_date: datetime.date | None
    ticket_no: str | None
    promised_at: datetime.datetime | None
    required: bool = True
    created_at: datetime.datetime | None = None


@dataclass(frozen=True)
class Receipt:
    receipt_id: str
    original_receipt_id: str | None
    store_id: str
    window_id: str | None
    ticket_no: str | None
    occurred_at: datetime.datetime
    uploaded_at: datetime.datetime | None
    display_time: str | None
    utc_offset: str | None
    fold: int | None
    completed: bool
    status: str | None

    @property
    def physical_id(self):
        return self.original_receipt_id or self.receipt_id


@dataclass
class Dataset:
    stores: list[Store]
    windows: list[Window]
    closures: list[Closure]
    tickets: list[Ticket]
    receipts: list[Receipt]
    policy: dict

    def store(self, store_id):
        for store in self.stores:
            if store.store_id == store_id:
                return store
        return None


def _list_from(raw, *keys):
    for key in keys:
        value = raw.get(key) if isinstance(raw, dict) else None
        if value:
            # Copy, because nested store records are appended below. A
            # caller's dataset must be safe to normalize more than once.
            return list(value)
    return []


def _normalise_dataset(raw):
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("Dataset must be a mapping")
    stores_raw = _list_from(raw, "stores", "store", "outlets", "branches")
    windows_raw = _list_from(raw, "windows", "service_windows", "business_windows")
    closures_raw = _list_from(raw, "closures", "temporary_closures", "approved_closures", "suspensions")
    tickets_raw = _list_from(raw, "tickets", "delivery_tickets", "promised_tickets", "required_tickets")
    receipts_raw = _list_from(raw, "receipts", "delivery_receipts", "deliveries", "uploads", "documents")

    # Convenience: windows, closures and tickets may be nested under a store.
    for store_raw in stores_raw:
        store_id = _as_text(_first(store_raw, "store_id", "id", "store", "code"))
        for key in ("windows", "service_windows", "business_windows"):
            for window_raw in store_raw.get(key, []) or []:
                windows_raw.append({**window_raw, "store_id": store_id})
        for key in ("closures", "temporary_closures", "approved_closures"):
            for closure_raw in store_raw.get(key, []) or []:
                closures_raw.append({**closure_raw, "store_id": store_id})
        for key in ("tickets", "delivery_tickets", "promised_tickets"):
            for ticket_raw in store_raw.get(key, []) or []:
                tickets_raw.append({**ticket_raw, "store_id": store_id})

    policy = raw.get("policy") or raw.get("rules") or {}
    stores = []
    for row in stores_raw:
        store_id = _as_text(_first(row, "store_id", "id", "store", "code"))
        if not store_id:
            raise ValueError("A store is missing store_id")
        tz = _first(row, "timezone", "tz", "time_zone", "tzid") or "UTC"
        stores.append(
            Store(
                store_id=store_id,
                name=_as_text(_first(row, "name", "label", default=store_id)),
                timezone=tz,
                policy=row.get("policy") or policy,
            )
        )
    store_by_id = {store.store_id: store for store in stores}

    windows = []
    for row in windows_raw:
        store_id = _as_text(_first(row, "store_id", "store", "outlet", "branch"))
        if store_id not in store_by_id:
            raise ValueError(f"Window references unknown store {store_id!r}")
        tz = _first(row, "timezone", "tz", "time_zone") or store_by_id[store_id].timezone
        opens_raw = _first(row, "opens_at", "start", "start_at", "open", "from")
        closes_raw = _first(row, "closes_at", "end", "end_at", "close", "to")
        opens_at = _parse_datetime(
            opens_raw,
            tz=tz,
            offset=_first(row, "utc_offset", "offset"),
            fold=_first(row, "fold", "open_fold"),
        )
        closes_at = _parse_datetime(
            closes_raw,
            tz=tz,
            offset=_first(row, "utc_offset", "offset"),
            fold=_first(row, "fold", "close_fold"),
        )
        if closes_at <= opens_at:
            raise ValueError(f"Window {row.get('window_id')!r} ends before it opens")
        service_date = _parse_date(_first(row, "service_date", "date"))
        if service_date is None:
            service_date = _local(opens_at, tz).date()
        windows.append(
            Window(
                window_id=_as_text(_first(row, "window_id", "id", "window", "code") or f"{store_id}-{service_date.isoformat()}"),
                store_id=store_id,
                opens_at=opens_at,
                closes_at=closes_at,
                service_date=service_date,
                timezone=tz,
                label=_as_text(_first(row, "label", "name")),
            )
        )

    closures = []
    for row in closures_raw:
        store_id = _as_text(_first(row, "store_id", "store", "outlet", "branch"))
        if store_id not in store_by_id:
            continue
        tz = _first(row, "timezone", "tz") or store_by_id[store_id].timezone
        starts_at = _parse_datetime(
            _first(row, "starts_at", "start", "from", "start_at"),
            tz=tz,
            offset=_first(row, "utc_offset", "offset"),
        )
        ends_at = _parse_datetime(
            _first(row, "ends_at", "end", "to", "end_at"),
            tz=tz,
            offset=_first(row, "utc_offset", "offset"),
        )
        approved_raw = _first(row, "approved", "is_approved", "approval", default=True)
        status = str(_first(row, "status", "state", default="")).lower()
        approved = _as_bool(approved_raw, default=True)
        if status and status not in ("approved", "active", "granted", "accepted"):
            approved = False
        approved_at = None
        raw_approved_at = _first(row, "approved_at", "approved_on", "granted_at")
        if raw_approved_at:
            approved_at = _parse_datetime(raw_approved_at, tz=tz)
        closures.append(
            Closure(
                closure_id=_as_text(_first(row, "closure_id", "id", "code") or f"{store_id}-{starts_at.isoformat()}"),
                store_id=store_id,
                starts_at=starts_at,
                ends_at=ends_at,
                approved=approved,
                approved_at=approved_at,
                reason=_as_text(_first(row, "reason", "note")),
                extends_closure_id=_as_text(_first(row, "extends_closure_id", "extends", "parent_id")),
            )
        )

    tickets = []
    for row in tickets_raw:
        store_id = _as_text(_first(row, "store_id", "store", "outlet", "branch"))
        if store_id not in store_by_id:
            raise ValueError(f"Ticket references unknown store {store_id!r}")
        tz = _first(row, "timezone", "tz") or store_by_id[store_id].timezone
        promised_raw = _first(row, "promised_at", "promised", "due_at", "due")
        promised_at = None
        if promised_raw:
            promised_at = _parse_datetime(
                promised_raw,
                tz=tz,
                offset=_first(row, "utc_offset", "offset"),
            )
        tickets.append(
            Ticket(
                ticket_id=_as_text(_first(row, "ticket_id", "id", "code") or f"{store_id}-{_first(row, 'ticket_no', 'number')}"),
                store_id=store_id,
                window_id=_as_text(_first(row, "window_id", "window")),
                service_date=_parse_date(_first(row, "service_date", "date")),
                ticket_no=_as_text(_first(row, "ticket_no", "ticket_number", "number")),
                promised_at=promised_at,
                required=_as_bool(_first(row, "required", "is_required", default=True), True),
                created_at=None,
            )
        )

    receipts = []
    for row in receipts_raw:
        store_id = _as_text(_first(row, "store_id", "store", "outlet", "branch"))
        if store_id not in store_by_id:
            raise ValueError(f"Receipt references unknown store {store_id!r}")
        tz = _first(row, "timezone", "tz") or store_by_id[store_id].timezone
        display = _first(row, "display_time", "local_time", "shown_at", "occurred_local")
        date_hint = _parse_date(_first(row, "service_date", "date"))
        if date_hint is None and display:
            parsed_display = _parse_date(str(display)[:10])
            if parsed_display:
                date_hint = parsed_display
        occurred_raw = _first(
            row,
            "occurred_at",
            "actual_at",
            "delivered_at",
            "received_at",
            "physical_time",
            "timestamp",
        )
        if occurred_raw is None:
            occurred_raw = display
        occurred_at = _parse_datetime(
            occurred_raw,
            tz=tz,
            offset=_first(row, "utc_offset", "offset", "tz_offset"),
            fold=_first(row, "fold", "isdst_fold"),
            date_hint=date_hint,
        )
        uploaded_raw = _first(row, "uploaded_at", "upload_time", "created_at", "recorded_at")
        uploaded_at = None
        if uploaded_raw:
            uploaded_at = _parse_datetime(uploaded_raw, tz=tz)
        completed_raw = _first(row, "completed", "is_completed", "complete", "signed")
        status = _as_text(_first(row, "status", "state", "result"))
        completed = _as_bool(completed_raw, default=True)
        if completed_raw is None and status:
            completed = status.lower() not in (
                "pending",
                "failed",
                "rejected",
                "cancelled",
                "canceled",
                "void",
                "duplicate",
            )
        receipts.append(
            Receipt(
                receipt_id=_as_text(_first(row, "receipt_id", "id", "document_id", "code")),
                original_receipt_id=_as_text(_first(row, "original_receipt_id", "original_id", "physical_id", "replaces")),
                store_id=store_id,
                window_id=_as_text(_first(row, "window_id", "window")),
                ticket_no=_as_text(_first(row, "ticket_no", "ticket_number", "number", "promised_ticket")),
                occurred_at=occurred_at,
                uploaded_at=uploaded_at,
                display_time=_as_text(display),
                utc_offset=_as_text(_first(row, "utc_offset", "offset", "tz_offset")),
                fold=int(_first(row, "fold", default=0) or 0) if _first(row, "fold") is not None else None,
                completed=completed,
                status=status,
            )
        )

    return Dataset(
        stores=stores,
        windows=windows,
        closures=closures,
        tickets=tickets,
        receipts=receipts,
        policy=policy,
    )


def _dataset_lists(raw):
    return {
        "stores": _list_from(raw, "stores"),
        "windows": _list_from(raw, "windows"),
        "closures": _list_from(raw, "closures"),
        "tickets": _list_from(raw, "tickets"),
        "receipts": _list_from(raw, "receipts"),
    }


def _coerce_dataset(value):
    if isinstance(value, Dataset):
        return value
    if isinstance(value, sqlite3.Connection):
        return dataset_from_connection(value)
    if value is None:
        raise ValueError("A dataset or SQLite connection is required")
    return _normalise_dataset(value)


def _apply_closure_extensions(closures, as_of):
    """Fold approved extensions into the closure they extend."""
    by_id = {closure.closure_id: closure for closure in closures}
    pending = [c for c in closures if c.extends_closure_id]
    for closure in pending:
        parent = by_id.get(closure.extends_closure_id)
        if parent is None:
            continue
        by_id[closure.closure_id] = Closure(
            closure_id=closure.closure_id,
            store_id=parent.store_id,
            starts_at=min(parent.starts_at, closure.starts_at),
            ends_at=max(parent.ends_at, closure.ends_at),
            approved=parent.approved and closure.approved,
            approved_at=max(
                [stamp for stamp in (parent.approved_at, closure.approved_at) if stamp is not None],
                default=None,
            ),
            reason=closure.reason or parent.reason,
            extends_closure_id=parent.closure_id,
        )
    return list(by_id.values())


def _approved_closures(dataset, as_of):
    closures = [closure for closure in dataset.closures if closure.approved and (as_of is None or closure.approved_at is None or closure.approved_at <= as_of)]
    return _apply_closure_extensions(closures, as_of)


def _closure_intervals(closures, store_id=None):
    return [(closure.starts_at, closure.ends_at) for closure in closures if store_id is None or closure.store_id == store_id]


def _effective_segments(window, intervals):
    """Return the parts of a window not covered by any closure interval."""
    segments = [(window.opens_at, window.closes_at)]
    for closed_start, closed_end in _merge_intervals(intervals):
        if closed_end <= window.opens_at or closed_start >= window.closes_at:
            continue
        next_segments = []
        for start, end in segments:
            if closed_end <= start or closed_start >= end:
                next_segments.append((start, end))
                continue
            if start < closed_start:
                next_segments.append((start, min(end, closed_start)))
            if closed_end < end:
                next_segments.append((max(start, closed_end), end))
        segments = next_segments
    return [(start, end) for start, end in segments if start < end]


def _in_segments(at, segments):
    return any(start <= at < end for start, end in segments)


def _first_effective_start(window, segments):
    if not segments:
        return None
    return segments[0][0]


def _window_closure_parts(window, intervals):
    parts = []
    for start, end in _merge_intervals(intervals):
        if _overlaps(start, end, window.opens_at, window.closes_at):
            parts.append(
                (
                    max(start, window.opens_at),
                    min(end, window.closes_at),
                )
            )
    return parts


def _ticket_key(ticket):
    return (ticket.ticket_no, ticket.ticket_id)


def _ticket_windows(dataset):
    """Assign tickets to at most one window, respecting explicit links.

    A ticket is allowed to be promised anywhere inside the window (not only
    near its opening). Explicit ``window_id`` links win; otherwise the
    promised instant selects the containing window, and a date-only ticket
    selects the first window on that service date.
    """
    ordered = sorted(dataset.windows, key=lambda w: (w.opens_at, w.closes_at))
    assigned = {}
    for ticket in dataset.tickets:
        if not ticket.required:
            continue
        store_windows = [w for w in ordered if w.store_id == ticket.store_id]
        window = None
        if ticket.window_id:
            window = next(
                (w for w in store_windows if w.window_id == ticket.window_id),
                None,
            )
        if window is None and ticket.promised_at is not None:
            window = next(
                (w for w in store_windows if w.opens_at <= ticket.promised_at < w.closes_at),
                None,
            )
        if window is None and ticket.service_date is not None:
            window = next(
                (w for w in store_windows if w.service_date == ticket.service_date),
                None,
            )
        if window is not None:
            assigned.setdefault(window.window_id, []).append(ticket)
    return assigned


def _ticket_service_date(ticket, dataset):
    if ticket.service_date is not None:
        return ticket.service_date
    if ticket.window_id:
        for window in dataset.windows:
            if window.window_id == ticket.window_id:
                return window.service_date
    if ticket.promised_at is not None:
        for window in dataset.windows:
            if window.store_id == ticket.store_id and window.opens_at <= ticket.promised_at < window.closes_at:
                return window.service_date
    return None


def _default_tickets_per_window(dataset, store_id):
    policy = dataset.policy or {}
    for key in ("tickets_per_window", "ticket_per_window", "default_tickets_per_window"):
        if key in policy:
            try:
                return int(policy[key])
            except (TypeError, ValueError):
                return 1
    # If the dataset has a ticket table for this store, trust it: do not
    # invent extra obligations on windows that did not have one scheduled.
    # When there is no ticket source, the conservative reading of "each store
    # has one delivery ticket" is one ticket per effective window.
    if any(ticket.store_id == store_id for ticket in dataset.tickets):
        return 0
    return 1


def _synthetic_ticket(window, number):
    return Ticket(
        ticket_id=f"__implicit__{window.window_id}__{number}",
        store_id=window.store_id,
        window_id=window.window_id,
        service_date=window.service_date,
        ticket_no=None,
        promised_at=None,
        required=True,
    )


def _tickets_for_window(dataset, window, assigned):
    tickets = list(assigned.get(window.window_id, []))
    if not tickets:
        for number in range(_default_tickets_per_window(dataset, window.store_id)):
            tickets.append(_synthetic_ticket(window, number))
    return tickets


def _ticket_state(ticket, window, segments):
    promised = ticket.promised_at
    if promised is None and segments:
        promised = _first_effective_start(window, segments)
    if promised is None or not segments:
        return {
            "ticket": ticket,
            "promised_at": None,
            "promised_local": None,
            "required": False,
            "reason": "no_effective_service",
        }
    if not _in_segments(promised, segments):
        return {
            "ticket": ticket,
            "promised_at": promised,
            "promised_local": _local_iso(promised, window.timezone),
            "required": False,
            "reason": "promised_in_closure_or_outside_window",
        }
    return {
        "ticket": ticket,
        "promised_at": promised,
        "promised_local": _local_iso(promised, window.timezone),
        "required": bool(ticket.required),
        "reason": None,
    }


def _ticket_matches(ticket_state, receipt):
    ticket = ticket_state["ticket"]
    if ticket.ticket_no is None:
        return True
    return receipt.ticket_no == ticket.ticket_no


def _assign_receipt(receipt, windows, closures):
    # Even an incomplete or rejected upload is attributed to its actual
    # window for audit purposes; ``completed`` only controls whether it can
    # prove a ticket, not where the physical event belongs.
    matching = [window for window in windows if window.store_id == receipt.store_id and window.opens_at <= receipt.occurred_at < window.closes_at]
    if not matching:
        return None
    if receipt.window_id:
        explicit = [w for w in matching if w.window_id == receipt.window_id]
        if explicit:
            return explicit[0]
        # An explicit window is metadata from the upload, not the physical
        # instant. The receipt belongs where it actually occurred.
    matching.sort(key=lambda w: (w.opens_at, w.closes_at))
    return matching[0]


def _closure_hit(receipt, closures):
    for closure in closures:
        if closure.store_id != receipt.store_id:
            continue
        if closure.starts_at <= receipt.occurred_at < closure.ends_at:
            return closure
    return None


def _receipt_report(receipt, window, closure, counted):
    if window is not None:
        local_occurred = _local(receipt.occurred_at, window.timezone)
        default_offset = _local_offset(receipt.occurred_at, window.timezone)
    else:
        local_occurred = receipt.occurred_at
        default_offset = receipt.utc_offset
    return {
        "receipt_id": receipt.receipt_id,
        "physical_id": receipt.physical_id,
        "original_receipt_id": receipt.original_receipt_id,
        "ticket_no": receipt.ticket_no,
        "occurred_at": _iso(receipt.occurred_at),
        "occurred_local": (local_occurred.isoformat() if local_occurred is not None else None),
        "display_time": receipt.display_time,
        "utc_offset": receipt.utc_offset or default_offset,
        "fold": receipt.fold,
        "uploaded_at": _iso(receipt.uploaded_at),
        "completed": receipt.completed,
        "status": receipt.status,
        "assigned_window_id": window.window_id if window else None,
        "assigned_service_date": (window.service_date.isoformat() if window else None),
        "outside_window": window is None,
        "in_closure": closure.closure_id if closure else None,
        "counted": bool(counted),
    }


def _window_report(window, dataset, closures, assigned, receipts, as_of):
    intervals = _closure_intervals(closures, window.store_id)
    segments = _effective_segments(window, intervals)
    closure_parts = _window_closure_parts(window, intervals)
    ticket_states = [_ticket_state(ticket, window, segments) for ticket in _tickets_for_window(dataset, window, assigned)]
    required_states = [state for state in ticket_states if state["required"]]
    receipt_reports = []
    completed_ticket_ids = set()
    counted_receipt_ids = set()

    for receipt in receipts:
        target = _assign_receipt(receipt, dataset.windows, closures)
        if target is None or target.window_id != window.window_id:
            continue
        closure = _closure_hit(receipt, closures)
        counted = False
        if not closure and receipt.completed:
            for state in required_states:
                if _ticket_matches(state, receipt):
                    counted = True
                    completed_ticket_ids.add(state["ticket"].ticket_id)
                    counted_receipt_ids.add(receipt.receipt_id)
                    break
        receipt_reports.append(_receipt_report(receipt, window, closure, counted))

    ticket_reports = []
    for state in ticket_states:
        ticket = state["ticket"]
        matching_receipts = [
            report for report in receipt_reports if report["counted"] and (ticket.ticket_no is None or report["ticket_no"] == ticket.ticket_no)
        ]
        ticket_reports.append(
            {
                "ticket_id": ticket.ticket_id,
                "ticket_no": ticket.ticket_no,
                "promised_at": _iso(state["promised_at"]),
                "promised_local": state["promised_local"],
                "required": bool(state["required"]),
                "excluded_reason": state["reason"],
                "completed": bool(matching_receipts),
                "receipt_ids": [r["receipt_id"] for r in matching_receipts],
                "physical_ids": sorted({r["physical_id"] for r in matching_receipts}),
            }
        )

    return {
        "window_id": window.window_id,
        "store_id": window.store_id,
        "service_date": window.service_date.isoformat(),
        "label": window.label,
        "timezone": window.timezone,
        "opens_at": _iso(window.opens_at),
        "closes_at": _iso(window.closes_at),
        "opens_local": window.opens_local,
        "closes_local": window.closes_local,
        "fully_closed": not segments,
        "open_segments": [[_iso(start), _iso(end)] for start, end in segments],
        "closure_ids": sorted(
            {
                closure.closure_id
                for closure in closures
                if closure.store_id == window.store_id and _overlaps(closure.starts_at, closure.ends_at, window.opens_at, window.closes_at)
            }
        ),
        "closure_parts": [[_iso(start), _iso(end)] for start, end in closure_parts],
        "tickets": ticket_reports,
        "receipts": receipt_reports,
        "required_tickets": len(required_states),
        "completed_tickets": len(completed_ticket_ids),
        "operating": bool(segments) and bool(required_states),
        "met": bool(segments) and len(completed_ticket_ids) >= len(required_states),
        "counted_receipt_ids": sorted(counted_receipt_ids),
    }


def _day_report(store, service_date, windows, dataset, closures, assigned, receipts, as_of):
    window_reports = [_window_report(window, dataset, closures, assigned, receipts, as_of) for window in windows]
    required = sum(window["required_tickets"] for window in window_reports if window["operating"])
    completed = sum(window["completed_tickets"] for window in window_reports if window["operating"])
    operating_windows = [window for window in window_reports if window["operating"]]
    day_start, day_end = _local_day_bounds(service_date, store.timezone)
    day_closed = _covers(_closure_intervals(closures, store.store_id), day_start, day_end)
    if operating_windows:
        status = "met" if completed >= required else "short"
        operating = True
    elif windows:
        has_closure = any(window["closure_ids"] for window in window_reports)
        if day_closed or all(w["fully_closed"] for w in window_reports) or has_closure:
            status = "closed"
        else:
            status = "no_valid_service"
        operating = False
    elif day_closed:
        status = "closed"
        operating = False
    else:
        return None

    return {
        "store_id": store.store_id,
        "store_name": store.name,
        "timezone": store.timezone,
        "service_date": service_date.isoformat(),
        "operating": operating,
        "closed": not operating,
        "status": status,
        "required_tickets": required,
        "completed_tickets": completed,
        "met": operating and completed >= required,
        "window_ids": [window["window_id"] for window in window_reports],
        "windows": window_reports,
        "closure_ids": sorted({closure_id for window in window_reports for closure_id in window["closure_ids"]}),
    }


def _store_month(store, dataset, closures, month_start, month_end, as_of, include_future):
    store_windows = [w for w in dataset.windows if w.store_id == store.store_id]
    month_windows = [w for w in store_windows if month_start <= w.service_date < month_end and (include_future or as_of is None or w.opens_at <= as_of)]
    assigned = _ticket_windows(dataset)
    store_receipts = [
        receipt
        for receipt in dataset.receipts
        if receipt.store_id == store.store_id and (as_of is None or receipt.uploaded_at is None or receipt.uploaded_at <= as_of)
    ]

    # Include closure-only days in the month, so a full-day suspension with no
    # window row still appears as closed and is not mistaken for missing data.
    dates = {window.service_date for window in month_windows}
    for closure in closures:
        if closure.store_id != store.store_id:
            continue
        day = _local(closure.starts_at, store.timezone).date()
        last_day = _local(closure.ends_at - datetime.timedelta(microseconds=1), store.timezone).date()
        while day <= last_day:
            if month_start <= day < month_end:
                dates.add(day)
            day += datetime.timedelta(days=1)

    days = []
    for service_date in sorted(dates):
        day_windows = [window for window in month_windows if window.service_date == service_date]
        day = _day_report(
            store,
            service_date,
            day_windows,
            dataset,
            closures,
            assigned,
            store_receipts,
            as_of,
        )
        if day is not None:
            days.append(day)

    operating_days = sum(1 for day in days if day["operating"])
    required_tickets = sum(day["required_tickets"] for day in days)
    completed_tickets = sum(day["completed_tickets"] for day in days)
    met_days = sum(1 for day in days if day["operating"] and day["met"])
    short_days = sum(1 for day in days if day["operating"] and not day["met"])

    # Receipts that resolve to no window are still auditable, but they never
    # create a service day or a completed ticket.
    outside_receipts = []
    for receipt in store_receipts:
        target = _assign_receipt(receipt, dataset.windows, closures)
        if target is not None:
            # A receipt assigned to another month's night shift belongs to
            # that report. It must not show up here merely because its local
            # calendar date falls over the month boundary.
            continue
        local_date = _local(receipt.occurred_at, store.timezone).date()
        if month_start <= local_date < month_end:
            closure = _closure_hit(receipt, closures)
            outside_receipts.append(_receipt_report(receipt, None, closure, False))

    return {
        "store_id": store.store_id,
        "name": store.name,
        "timezone": store.timezone,
        "operating_days": operating_days,
        "closed_days": sum(1 for day in days if not day["operating"]),
        "service_days": len(days),
        "required_tickets": required_tickets,
        "completed_tickets": completed_tickets,
        "met_days": met_days,
        "short_days": short_days,
        "on_target": len(days) == 0 or short_days == 0,
        "days": days,
        "outside_window_receipts": outside_receipts,
    }


def build_report(
    data,
    month,
    *,
    as_of=None,
    store_ids=None,
    include_future=True,
    issued_at=None,
):
    """Build a monthly service-day report without writing it.

    ``data`` can be a mapping in the documented shape, a :class:`Dataset`, or
    a ``sqlite3`` connection containing the ``store_service_*`` tables.
    """
    dataset = _coerce_dataset(data)
    month_start, month_end = _month_bounds(month)
    as_of_dt = _parse_datetime(as_of, tz="UTC") if as_of not in (None, "") else None
    issued_dt = _parse_datetime(issued_at, tz="UTC") if issued_at not in (None, "") else None
    closures = _approved_closures(dataset, as_of_dt)
    selected = set(store_ids) if store_ids else None
    stores = []
    for store in dataset.stores:
        if selected is not None and store.store_id not in selected:
            continue
        stores.append(
            _store_month(
                store,
                dataset,
                closures,
                month_start,
                month_end,
                as_of_dt,
                include_future,
            )
        )

    days = [day for store in stores for day in store["days"]]
    operating_store_days = sum(store["operating_days"] for store in stores)
    closed_store_days = sum(store["closed_days"] for store in stores)
    required_tickets = sum(store["required_tickets"] for store in stores)
    completed_tickets = sum(store["completed_tickets"] for store in stores)
    met_days = sum(store["met_days"] for store in stores)
    short_days = sum(store["short_days"] for store in stores)
    return {
        "ok": True,
        "month": month,
        "as_of": _iso(as_of_dt),
        "issued_at": _iso(issued_dt),
        "include_future": bool(include_future),
        "report_id": None,
        "id": None,
        "revision": None,
        "supersedes_report_id": None,
        "store_ids": [store["store_id"] for store in stores],
        "summary": {
            "stores": len(stores),
            "service_days": len(days),
            "operating_store_days": operating_store_days,
            "closed_store_days": closed_store_days,
            "denominator": operating_store_days,
            "operating_stores": len([store for store in stores if any(day["operating"] for day in store["days"])]),
            "required_tickets": required_tickets,
            "completed_tickets": completed_tickets,
            "met_days": met_days,
            "short_days": short_days,
            "on_target": short_days == 0,
        },
        "stores": stores,
        "days": days,
    }


def ensure_schema(conn):
    """Create the ``store_service_*`` tables if they do not exist."""
    conn.executescript(SCHEMA_SQL)


def _read_table(conn, candidates):
    for table in candidates:
        try:
            cursor = conn.execute(f"SELECT * FROM {table}")
        except sqlite3.OperationalError:
            continue
        rows = cursor.fetchall()
        columns = [d[0] for d in cursor.description or ()]
        if not rows:
            return []
        if isinstance(rows[0], dict) or hasattr(rows[0], "keys"):
            return [dict(row) for row in rows]
        return [dict(zip(columns, row)) for row in rows]
    return []


def dataset_from_connection(conn):
    """Read a dataset from the documented ``store_service_*`` tables.

    Plain ``stores``/``windows``/``closures``/``tickets``/``receipts`` tables
    are also accepted, which makes it easy to attach the ledger to an
    existing monthly-report database.
    """
    raw = {
        "stores": _read_table(conn, ("store_service_stores", "stores", "store_service_stores_table")),
        "windows": _read_table(conn, ("store_service_windows", "windows", "service_windows")),
        "closures": _read_table(conn, ("store_service_closures", "closures", "temporary_closures")),
        "tickets": _read_table(conn, ("store_service_tickets", "tickets", "delivery_tickets")),
        "receipts": _read_table(conn, ("store_service_receipts", "receipts", "delivery_receipts")),
    }
    return _normalise_dataset(raw)


def _insert_dataset(conn, raw):
    ensure_schema(conn)
    if not isinstance(raw, dict):
        raise ValueError("Import data must be a mapping")
    dataset = _normalise_dataset(raw)
    # An import replaces the current source data. Earlier report revisions
    # remain in the report tables as immutable snapshots.
    for table in (
        "store_service_receipts",
        "store_service_tickets",
        "store_service_closures",
        "store_service_windows",
        "store_service_stores",
    ):
        conn.execute(f"DELETE FROM {table}")
    conn.executemany(
        "INSERT OR REPLACE INTO store_service_stores (store_id, name, timezone) VALUES (:store_id, :name, :timezone)",
        [
            {
                "store_id": store.store_id,
                "name": store.name,
                "timezone": store.timezone,
            }
            for store in dataset.stores
        ],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO store_service_windows"
        " (window_id, store_id, opens_at, closes_at, service_date, timezone, label)"
        " VALUES (:window_id, :store_id, :opens_at, :closes_at, :service_date,"
        " :timezone, :label)",
        [
            {
                "window_id": window.window_id,
                "store_id": window.store_id,
                "opens_at": _iso(window.opens_at),
                "closes_at": _iso(window.closes_at),
                "service_date": window.service_date.isoformat(),
                "timezone": window.timezone,
                "label": window.label,
            }
            for window in dataset.windows
        ],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO store_service_closures"
        " (closure_id, store_id, starts_at, ends_at, approved, approved_at,"
        " reason, extends_closure_id) VALUES (:closure_id, :store_id, :starts_at,"
        " :ends_at, :approved, :approved_at, :reason, :extends_closure_id)",
        [
            {
                "closure_id": closure.closure_id,
                "store_id": closure.store_id,
                "starts_at": _iso(closure.starts_at),
                "ends_at": _iso(closure.ends_at),
                "approved": 1 if closure.approved else 0,
                "approved_at": _iso(closure.approved_at),
                "reason": closure.reason,
                "extends_closure_id": closure.extends_closure_id,
            }
            for closure in dataset.closures
        ],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO store_service_tickets"
        " (ticket_id, store_id, window_id, service_date, ticket_no, promised_at,"
        " required, created_at) VALUES (:ticket_id, :store_id, :window_id,"
        " :service_date, :ticket_no, :promised_at, :required, :created_at)",
        [
            {
                "ticket_id": ticket.ticket_id,
                "store_id": ticket.store_id,
                "window_id": ticket.window_id,
                "service_date": (ticket.service_date.isoformat() if ticket.service_date else None),
                "ticket_no": ticket.ticket_no,
                "promised_at": _iso(ticket.promised_at),
                "required": 1 if ticket.required else 0,
                "created_at": _iso(ticket.created_at),
            }
            for ticket in dataset.tickets
        ],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO store_service_receipts"
        " (receipt_id, original_receipt_id, store_id, window_id, ticket_no,"
        " occurred_at, display_time, utc_offset, fold, uploaded_at, completed,"
        " status) VALUES (:receipt_id, :original_receipt_id, :store_id,"
        " :window_id, :ticket_no, :occurred_at, :display_time, :utc_offset,"
        " :fold, :uploaded_at, :completed, :status)",
        [
            {
                "receipt_id": receipt.receipt_id,
                "original_receipt_id": receipt.original_receipt_id,
                "store_id": receipt.store_id,
                "window_id": receipt.window_id,
                "ticket_no": receipt.ticket_no,
                "occurred_at": _iso(receipt.occurred_at),
                "display_time": receipt.display_time,
                "utc_offset": receipt.utc_offset,
                "fold": receipt.fold,
                "uploaded_at": _iso(receipt.uploaded_at),
                "completed": 1 if receipt.completed else 0,
                "status": receipt.status,
            }
            for receipt in dataset.receipts
        ],
    )
    return dataset


def issue_report(conn, month, *, issued_at=None, as_of=None, store_ids=None, include_future=True):
    """Compute and persist an immutable report revision."""
    ensure_schema(conn)
    issued_dt = _parse_datetime(issued_at, tz="UTC") if issued_at not in (None, "") else _parse_datetime("now", tz="UTC")
    as_of_dt = _parse_datetime(as_of, tz="UTC") if as_of not in (None, "") else issued_dt
    dataset = dataset_from_connection(conn)
    report = build_report(
        dataset,
        month,
        as_of=as_of_dt,
        store_ids=store_ids,
        include_future=include_future,
        issued_at=issued_dt,
    )
    report["issued_at"] = _iso(issued_dt)
    report["as_of"] = _iso(as_of_dt)
    existing = conn.execute(
        "SELECT COALESCE(MAX(revision), 0) FROM store_service_reports WHERE month = ?",
        (month,),
    ).fetchone()[0]
    revision = existing + 1
    store_filter = json.dumps(sorted(store_ids)) if store_ids else None
    created_at = _iso(_parse_datetime("now", tz="UTC"))
    conn.execute(
        "INSERT INTO store_service_reports (month, revision, issued_at, as_of,"
        " supersedes_report_id, store_filter, report_json, created_at)"
        " VALUES (?, ?, ?, ?, NULL, ?, ?, ?)",
        (
            month,
            revision,
            report["issued_at"],
            report["as_of"],
            store_filter,
            json.dumps(report, ensure_ascii=False, sort_keys=True),
            created_at,
        ),
    )
    report_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    report["report_id"] = report_id
    report["id"] = report_id
    report["revision"] = revision
    report["supersedes_report_id"] = None
    conn.execute(
        "UPDATE store_service_reports SET report_json = ? WHERE report_id = ?",
        (json.dumps(report, ensure_ascii=False, sort_keys=True), report_id),
    )
    _save_report_days(conn, report_id, report)
    return report


def _save_report_days(conn, report_id, report):
    conn.executemany(
        "INSERT OR REPLACE INTO store_service_report_days"
        " (report_id, store_id, service_date, operating, status,"
        " required_tickets, completed_tickets, met, window_ids)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                report_id,
                day["store_id"],
                day["service_date"],
                1 if day["operating"] else 0,
                day["status"],
                day["required_tickets"],
                day["completed_tickets"],
                1 if day["met"] else 0,
                json.dumps(day["window_ids"]),
            )
            for day in report["days"]
        ],
    )


def _report_row(conn, report_id):
    return conn.execute("SELECT * FROM store_service_reports WHERE report_id = ?", (report_id,)).fetchone()


def _row_dict(row, columns):
    if isinstance(row, dict):
        return dict(row)
    if hasattr(row, "keys"):
        return dict(row)
    return dict(zip(columns, row))


def load_report(conn, report_id):
    """Load a persisted report revision, or ``None`` if it does not exist."""
    row = _report_row(conn, report_id)
    if row is None:
        return None
    return json.loads(
        _row_dict(row, ["report_json", "month", "revision", "issued_at", "as_of", "supersedes_report_id", "store_filter", "created_at", "report_id"])[
            "report_json"
        ]
    )


def list_reports(conn, month=None):
    sql = "SELECT report_id, month, revision, issued_at, as_of, supersedes_report_id FROM store_service_reports"
    params = []
    if month:
        sql += " WHERE month = ?"
        params.append(month)
    sql += " ORDER BY month, revision"
    columns = ["report_id", "month", "revision", "issued_at", "as_of", "supersedes_report_id"]
    return [_row_dict(row, columns) for row in conn.execute(sql, params).fetchall()]


def reissue_report(conn, report_id, *, issued_at=None, as_of=None, store_ids=None):
    """Recompute a report as a new revision that supersedes the old one.

    The old revision is never modified. Closure extensions and late uploads
    that arrived after issuance are therefore visible only in the new
    revision, and a day can change from operating to closed (or the other way
    around) without rewriting history.
    """
    ensure_schema(conn)
    previous_row = _report_row(conn, report_id)
    if previous_row is None:
        return None
    previous = _row_dict(
        previous_row,
        [
            "report_id",
            "month",
            "revision",
            "issued_at",
            "as_of",
            "supersedes_report_id",
            "store_filter",
            "report_json",
            "created_at",
        ],
    )
    month = previous["month"]
    revision = (
        conn.execute(
            "SELECT COALESCE(MAX(revision), 0) FROM store_service_reports WHERE month = ?",
            (month,),
        ).fetchone()[0]
        + 1
    )
    issued_dt = _parse_datetime(issued_at, tz="UTC") if issued_at not in (None, "") else _parse_datetime("now", tz="UTC")
    as_of_dt = _parse_datetime(as_of, tz="UTC") if as_of not in (None, "") else issued_dt
    filter_value = store_ids
    if filter_value is None and previous["store_filter"]:
        filter_value = json.loads(previous["store_filter"])
    dataset = dataset_from_connection(conn)
    report = build_report(
        dataset,
        month,
        as_of=as_of_dt,
        store_ids=filter_value,
        issued_at=issued_dt,
    )
    report["issued_at"] = _iso(issued_dt)
    report["as_of"] = _iso(as_of_dt)
    report["revision"] = revision
    report["supersedes_report_id"] = report_id
    report["report_id"] = None
    store_filter = json.dumps(sorted(filter_value)) if filter_value else None
    created_at = _iso(_parse_datetime("now", tz="UTC"))
    conn.execute(
        "INSERT INTO store_service_reports (month, revision, issued_at, as_of,"
        " supersedes_report_id, store_filter, report_json, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            month,
            revision,
            report["issued_at"],
            report["as_of"],
            report_id,
            store_filter,
            json.dumps(report, ensure_ascii=False, sort_keys=True),
            created_at,
        ),
    )
    new_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    report["report_id"] = new_id
    report["id"] = new_id
    conn.execute(
        "UPDATE store_service_reports SET report_json = ? WHERE report_id = ?",
        (json.dumps(report, ensure_ascii=False, sort_keys=True), new_id),
    )
    _save_report_days(conn, new_id, report)
    return report


def compare_reports(conn, left_report_id, right_report_id):
    """Compare two persisted revisions for denominator, tickets and days."""
    left = load_report(conn, left_report_id)
    right = load_report(conn, right_report_id)
    if left is None or right is None:
        return None
    left_days = {(day["store_id"], day["service_date"]): day for day in left["days"]}
    right_days = {(day["store_id"], day["service_date"]): day for day in right["days"]}
    changes = []
    for key in sorted(set(left_days) | set(right_days)):
        before = left_days.get(key)
        after = right_days.get(key)
        if before == after:
            continue
        changes.append(
            {
                "store_id": key[0],
                "service_date": key[1],
                "left": _day_delta(before),
                "right": _day_delta(after),
            }
        )
    return {
        "ok": True,
        "left_report_id": left_report_id,
        "right_report_id": right_report_id,
        "month": right["month"],
        "denominator": {
            "left": left["summary"]["denominator"],
            "right": right["summary"]["denominator"],
            "delta": right["summary"]["denominator"] - left["summary"]["denominator"],
        },
        "completed_tickets": {
            "left": left["summary"]["completed_tickets"],
            "right": right["summary"]["completed_tickets"],
            "delta": right["summary"]["completed_tickets"] - left["summary"]["completed_tickets"],
        },
        "required_tickets": {
            "left": left["summary"]["required_tickets"],
            "right": right["summary"]["required_tickets"],
            "delta": right["summary"]["required_tickets"] - left["summary"]["required_tickets"],
        },
        "days": changes,
    }


def _day_delta(day):
    if day is None:
        return None
    return {
        "operating": day["operating"],
        "status": day["status"],
        "required_tickets": day["required_tickets"],
        "completed_tickets": day["completed_tickets"],
        "met": day["met"],
        "window_ids": day["window_ids"],
    }


def _sample_dataset():
    """The two-store acceptance sample.

    Store A's Monday night shift runs Monday 22:00 through Tuesday 02:00.
    The delivery at 01:00 Tuesday is uploaded a day late, so the first
    issuance is short one ticket and a later supplement meets the target.
    Store B experiences the local clock falling back at 01:00 on 2026-11-01.
    Two physical originals display 01:30; the -04:00 one is inside an
    approved closure and the -05:00 one is after the clock change and valid.
    """
    return {
        "stores": [
            {"store_id": "A", "name": "Store A", "timezone": "America/New_York"},
            {"store_id": "B", "name": "Store B", "timezone": "America/New_York"},
        ],
        "windows": [
            {
                "window_id": "A-2026-10-26",
                "store_id": "A",
                "opens_at": "2026-10-26T22:00:00-04:00",
                "closes_at": "2026-10-27T02:00:00-04:00",
                "service_date": "2026-10-26",
                "label": "Monday night shift",
            },
            {
                "window_id": "A-2026-11-02",
                "store_id": "A",
                "opens_at": "2026-11-02T22:00:00-05:00",
                "closes_at": "2026-11-03T02:00:00-05:00",
                "service_date": "2026-11-02",
                "label": "Monday night shift",
            },
            {
                "window_id": "B-2026-11-01",
                "store_id": "B",
                "opens_at": "2026-11-01T00:00:00-04:00",
                "closes_at": "2026-11-01T03:00:00-05:00",
                "service_date": "2026-11-01",
                "label": "Clock fallback shift",
            },
            {
                "window_id": "B-2026-11-02",
                "store_id": "B",
                "opens_at": "2026-11-02T00:00:00-05:00",
                "closes_at": "2026-11-02T04:00:00-05:00",
                "service_date": "2026-11-02",
                "label": "Short shift",
            },
        ],
        "closures": [
            {
                "closure_id": "B-CL-1101",
                "store_id": "B",
                "starts_at": "2026-11-01T01:00:00-04:00",
                "ends_at": "2026-11-01T01:59:00-04:00",
                "approved": 1,
                "approved_at": "2026-10-30T12:00:00-04:00",
                "reason": "approved temporary closure",
            },
            {
                "closure_id": "B-CL-1102-FULL",
                "store_id": "B",
                "starts_at": "2026-11-02T00:00:00-05:00",
                "ends_at": "2026-11-02T04:00:00-05:00",
                "approved": 1,
                "approved_at": "2026-11-05T12:00:00-05:00",
                "reason": "full-day temporary closure approved after first issue",
            },
        ],
        "tickets": [
            {
                "ticket_id": "A-1026-T1",
                "store_id": "A",
                "window_id": "A-2026-10-26",
                "service_date": "2026-10-26",
                "ticket_no": "A-1026-01",
                "promised_at": "2026-10-26T22:00:00-04:00",
            },
            {
                "ticket_id": "A-1102-T1",
                "store_id": "A",
                "window_id": "A-2026-11-02",
                "service_date": "2026-11-02",
                "ticket_no": "A-1102-01",
                "promised_at": "2026-11-02T22:00:00-05:00",
            },
            {
                "ticket_id": "B-1101-T2",
                "store_id": "B",
                "window_id": "B-2026-11-01",
                "service_date": "2026-11-01",
                "ticket_no": "B-1101-02",
                "promised_at": "2026-11-01T01:32:00-05:00",
            },
            {
                "ticket_id": "B-1102-T1",
                "store_id": "B",
                "window_id": "B-2026-11-02",
                "service_date": "2026-11-02",
                "ticket_no": "B-1102-01",
                "promised_at": "2026-11-02T00:00:00-05:00",
            },
        ],
        "receipts": [
            {
                "receipt_id": "A-1026-R1",
                "store_id": "A",
                "window_id": "A-2026-10-26",
                "ticket_no": "A-1026-01",
                "occurred_at": "2026-10-27T01:00:00-04:00",
                "uploaded_at": "2026-10-28T09:00:00-04:00",
                "completed": 1,
            },
            {
                "receipt_id": "A-1102-R1",
                "store_id": "A",
                "window_id": "A-2026-11-02",
                "ticket_no": "A-1102-01",
                "occurred_at": "2026-11-03T01:00:00-05:00",
                "display_time": "2026-11-03T01:00:00-05:00",
                "utc_offset": "-05:00",
                "uploaded_at": "2026-11-04T09:00:00-05:00",
                "completed": 1,
            },
            {
                "receipt_id": "B-1101-R1",
                "original_receipt_id": "B-1101-P1",
                "store_id": "B",
                "window_id": "B-2026-11-01",
                "ticket_no": "B-1101-02",
                "occurred_at": "2026-11-01T01:30:00-04:00",
                "display_time": "2026-11-01T01:30:00",
                "utc_offset": "-04:00",
                "fold": 0,
                "uploaded_at": "2026-11-01T02:10:00-05:00",
                "completed": 1,
            },
            {
                "receipt_id": "B-1101-R2",
                "original_receipt_id": "B-1101-P2",
                "store_id": "B",
                "window_id": "B-2026-11-01",
                "ticket_no": "B-1101-02",
                "occurred_at": "2026-11-01T01:30:00-05:00",
                "display_time": "2026-11-01T01:30:00",
                "utc_offset": "-05:00",
                "fold": 1,
                "uploaded_at": "2026-11-01T02:20:00-05:00",
                "completed": 1,
            },
            {
                "receipt_id": "B-1101-R2-RESEND",
                "original_receipt_id": "B-1101-P2",
                "store_id": "B",
                "window_id": "B-2026-11-01",
                "ticket_no": "B-1101-02",
                "occurred_at": "2026-11-01T01:30:00-05:00",
                "display_time": "2026-11-01T01:30:00",
                "utc_offset": "-05:00",
                "fold": 1,
                "uploaded_at": "2026-11-02T09:00:00-05:00",
                "completed": 1,
            },
            {
                "receipt_id": "B-1101-R3",
                "original_receipt_id": "B-1101-P3",
                "store_id": "B",
                "window_id": "B-2026-11-01",
                "ticket_no": "B-1101-02",
                "occurred_at": "2026-11-01T01:30:00-05:00",
                "display_time": "2026-11-01T01:30:00",
                "utc_offset": "-05:00",
                "fold": 1,
                "uploaded_at": "2026-11-02T10:00:00-05:00",
                "completed": 1,
            },
        ],
    }


SAMPLE_DATASET = _sample_dataset()


def sample_reports():
    """Return the sample's official and supplemental report revisions.

    These are computed in a throwaway in-memory database so the sample is
    fully exercised through the same issue/reissue code path as real data.
    """
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        _insert_dataset(conn, SAMPLE_DATASET)
        official = issue_report(
            conn,
            "2026-11",
            issued_at="2026-11-03T12:00:00-05:00",
            as_of="2026-11-03T12:00:00-05:00",
        )
        supplement = reissue_report(
            conn,
            official["report_id"],
            issued_at="2026-11-06T12:00:00-05:00",
            as_of="2026-11-06T12:00:00-05:00",
        )
        return {
            "official": official,
            "supplement": supplement,
            "comparison": compare_reports(conn, official["report_id"], supplement["report_id"]),
        }
    finally:
        conn.close()


def _html_report(report, *, sample=False, title=None):
    """Small standalone HTML view, used when no format is requested."""
    import html

    def esc(value):
        return html.escape("" if value is None else str(value))

    summary = report["summary"]
    rows = []
    for store in report["stores"]:
        for day in store["days"]:
            rows.append(
                "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
                    esc(store["store_id"]),
                    esc(day["service_date"]),
                    esc(day["timezone"]),
                    esc(day["status"]),
                    esc(day["required_tickets"]),
                    esc(day["completed_tickets"]),
                    esc("yes" if day["met"] else "no"),
                )
            )
    samples = ""
    if sample:
        samples = '<p><a href="?sample=1&amp;format=json">sample JSON</a> | <a href="/-/store-service-days/sample">sample report</a></p>'
    return """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>{}</title></head>
<body>
<h1>{}</h1>
{}
<p>Period {}. Operating store-days: {}. Closed store-days: {}. Completed tickets:
{} of {} required. On target: {}.</p>
<table border="1" cellspacing="0" cellpadding="4">
<thead><tr><th>Store</th><th>Service date</th><th>Timezone</th><th>Status</th>
<th>Required</th><th>Completed</th><th>Met</th></tr></thead>
<tbody>{}</tbody></table>
</body></html>""".format(
        esc(title or "Store service days"),
        esc(title or "Store service days"),
        samples,
        esc(report["month"]),
        esc(summary["operating_store_days"]),
        esc(summary["closed_store_days"]),
        esc(summary["completed_tickets"]),
        esc(summary["required_tickets"]),
        esc("yes" if summary["on_target"] else "no"),
        "".join(rows),
    )


# ---------------------------------------------------------------------------
# Datasette integration
# ---------------------------------------------------------------------------

PLUGIN_NAMES = (
    "datasette-store-service-days",
    "store-service-days",
    "store_service_days",
    "datasette_store_service_days",
)


def _plugin_config(datasette):
    for name in PLUGIN_NAMES:
        config = datasette.plugin_config(name)
        if config:
            return config
    return {}


def _month_or_default(value):
    if value:
        return value
    today = datetime.datetime.now(UTC).date()
    return f"{today.year:04d}-{today.month:02d}"


def _format_is_json(request):
    return bool(request.url_vars.get("format")) or (request.args.get("format") == "json")


def _json_response(datasette, data, status=200):
    from datasette.utils import add_cors_headers
    from datasette.utils.asgi import Response

    headers = {}
    if datasette.cors:
        add_cors_headers(headers)
    return Response.json(data, status=status, headers=headers)


def _html_response(body, status=200):
    from datasette.utils.asgi import Response

    return Response.html(body, status=status)


def _has_tables(conn):
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
        " AND (name LIKE 'store_service_%' OR name IN"
        " ('windows', 'service_windows', 'delivery_tickets',"
        " 'delivery_receipts'))"
    ).fetchall()
    names = {row[0] for row in rows}
    if any(name.startswith("store_service_") for name in names):
        return True
    # A generic schema is only treated as a ledger when it has both sides
    # of the model: windows and at least one ticket or receipt source.
    return bool(names & {"windows", "service_windows"} and names & {"delivery_tickets", "delivery_receipts", "tickets", "receipts"})


async def _database_candidates(datasette):
    candidates = []
    for name, db in datasette.databases.items():
        if name.startswith("_"):
            continue
        try:
            found = await db.execute_fn(_has_tables)
        except Exception:
            found = False
        if found:
            candidates.append(db)
    return candidates


async def _select_database(datasette, request):
    config = _plugin_config(datasette)
    requested = request.args.get("database") or config.get("database")
    if requested:
        try:
            return datasette.get_database(requested)
        except KeyError:
            from datasette.utils.asgi import NotFound

            raise NotFound(f"Database not found: {requested}")
    candidates = await _database_candidates(datasette)
    if candidates:
        return candidates[0]
    return None


async def _dataset_for_request(datasette, request):
    config = _plugin_config(datasette)
    if request.args.get("sample") or config.get("sample"):
        return SAMPLE_DATASET, None
    if config.get("dataset"):
        return config["dataset"], None
    db = await _select_database(datasette, request)
    if db is not None:
        return await db.execute_fn(dataset_from_connection), db
    # A Datasette instance with no ledger tables still has a usable sample
    # so the service-day report can be explored and tested from a fresh
    # instance.
    return SAMPLE_DATASET, None


def _filtered_report(report, request):
    store_filter = request.args.get("store")
    if store_filter:
        report = dict(report)
        report["stores"] = [store for store in report["stores"] if store["store_id"] == store_filter]
        report["days"] = [day for day in report["days"] if day["store_id"] == store_filter]
    return report


def _paginate_days(report, request):
    try:
        page = max(int(request.args.get("page", "1")), 1)
    except ValueError:
        page = 1
    try:
        page_size = min(max(int(request.args.get("page_size", "50")), 1), 1000)
    except ValueError:
        page_size = 50
    days = report["days"]
    page_count = max((len(days) + page_size - 1) // page_size, 1)
    page = min(page, page_count)
    start = (page - 1) * page_size
    paged = dict(report)
    paged["days"] = days[start : start + page_size]
    paged["days_page"] = {
        "page": page,
        "page_size": page_size,
        "page_count": page_count,
        "total": len(days),
        "next": page + 1 if page < page_count else None,
        "previous": page - 1 if page > 1 else None,
    }
    return paged


async def _load_persisted_report(datasette, request, db, report_id):
    if db is None:
        return None
    try:
        report_id = int(report_id)
    except (TypeError, ValueError):
        return None
    return await db.execute_fn(lambda conn: load_report(conn, report_id))


def _request_path(request):
    path = (request.scope.get("route_path") or request.path).rstrip("/")
    if path.endswith(".json"):
        path = path[:-5]
    return path


async def store_service_days_view(request, datasette):
    """GET handler for the service-day ledger and report revisions."""
    from datasette.utils.asgi import NotFound

    config = _plugin_config(datasette)
    path = _request_path(request)
    route_report_id = request.url_vars.get("report_id")
    query_report_id = request.args.get("report")
    if route_report_id or query_report_id:
        db = await _select_database(datasette, request)
        report = await _load_persisted_report(datasette, request, db, route_report_id or query_report_id)
        if report is None:
            raise NotFound("Report not found")
        fmt = _format_is_json(request)
        report = _filtered_report(_paginate_days(report, request), request)
        if fmt:
            return _json_response(datasette, report)
        return _html_response(_html_report(report, title=f"Report {report['report_id']}"))

    if path.endswith("/sample"):
        sample = sample_reports()
        if _format_is_json(request):
            return _json_response(datasette, {"ok": True, "sample": sample})
        return _html_response(
            _html_report(
                sample["official"],
                sample=True,
                title="Store service-day sample (two stores)",
            )
        )

    if path.endswith("/reports") or request.args.get("reports"):
        db = await _select_database(datasette, request)
        if db is None:
            return _json_response(datasette, {"ok": True, "reports": []})
        reports = await db.execute_fn(lambda conn: list_reports(conn, request.args.get("month")))
        if _format_is_json(request):
            return _json_response(datasette, {"ok": True, "reports": reports})
        rows = "".join(
            "<tr><td><a href='/-/store-service-days/reports/{}'>{}</a></td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
                row["report_id"],
                row["report_id"],
                row["month"],
                row["revision"],
                row["issued_at"],
            )
            for row in reports
        )
        return _html_response(
            "<h1>Store service-day reports</h1><table border='1'>"
            "<thead><tr><th>Report</th><th>Month</th><th>Revision</th>"
            "<th>Issued</th></tr></thead><tbody>{}</tbody></table>".format(rows)
        )

    if path.endswith("/compare") or request.args.get("compare"):
        ids = [bit.strip() for bit in (request.args.get("compare") or "").split(",") if bit.strip()]
        if len(ids) != 2:
            return _json_response(
                datasette,
                {
                    "ok": False,
                    "error": "compare must be two report ids, e.g. 1,2",
                    "status": 400,
                },
                400,
            )
        db = await _select_database(datasette, request)
        if db is None:
            raise NotFound("Report not found")
        try:
            left, right = (int(bit) for bit in ids)
        except ValueError:
            raise NotFound("Report not found")
        comparison = await db.execute_fn(lambda conn: compare_reports(conn, left, right))
        if comparison is None:
            raise NotFound("Report not found")
        if _format_is_json(request):
            return _json_response(datasette, comparison)
        report = await _load_persisted_report(datasette, request, db, right)
        return _html_response(
            _html_report(
                report,
                title="Comparison: report {} vs {}".format(left, right),
            )
        )

    month = request.url_vars.get("month") or request.args.get("month") or config.get("default_month")
    month = _month_or_default(month)
    try:
        _month_bounds(month)
    except ValueError as exc:
        return _json_response(
            datasette,
            {"ok": False, "error": str(exc), "status": 400},
            400,
        )
    dataset, db = await _dataset_for_request(datasette, request)
    as_of = request.args.get("as_of") or config.get("as_of")
    store_ids = None
    store_id = request.url_vars.get("store_id") or request.args.get("store")
    if store_id:
        store_ids = [store_id]
    try:
        report = build_report(
            dataset,
            month,
            as_of=as_of,
            store_ids=store_ids,
            include_future=_as_bool(
                request.args.get("include_future") or config.get("include_future", True),
                True,
            ),
        )
    except ValueError as exc:
        return _json_response(
            datasette,
            {"ok": False, "error": str(exc), "status": 400},
            400,
        )
    report = _filtered_report(_paginate_days(report, request), request)
    if _format_is_json(request):
        return _json_response(datasette, report)
    return _html_response(
        _html_report(
            report,
            sample=bool(request.args.get("sample")),
            title="Store service-day report for {}".format(month),
        )
    )


async def store_service_days_issue_view(request, datasette):
    """POST endpoint that issues a new immutable report revision."""
    from datasette.utils.asgi import Forbidden

    await datasette.ensure_permission(action="view-instance", actor=request.actor)
    db = await _select_database(datasette, request)
    if db is None or not db.is_mutable:
        raise Forbidden("No writable database with store service tables")
    if request.method == "GET":
        return _json_response(
            datasette,
            {
                "ok": False,
                "error": "POST a JSON body with month (and optional issued_at, as_of)",
                "status": 405,
            },
            405,
        )
    if request.headers.get("content-type", "").startswith("application/json"):
        payload = await request.json()
    else:
        payload = await request.post_vars()
    month = _month_or_default(payload.get("month"))
    try:
        _month_bounds(month)
    except ValueError as exc:
        return _json_response(datasette, {"ok": False, "error": str(exc), "status": 400}, 400)
    store_ids = payload.get("store_ids")
    if isinstance(store_ids, str):
        store_ids = [bit.strip() for bit in store_ids.split(",") if bit.strip()]
    report = await db.execute_write_fn(
        lambda conn: issue_report(
            conn,
            month,
            issued_at=payload.get("issued_at"),
            as_of=payload.get("as_of"),
            store_ids=store_ids,
        )
    )
    return _json_response(datasette, report, 201)


async def store_service_days_reissue_view(request, datasette):
    """POST endpoint that recomputes a report as a new revision."""
    from datasette.utils.asgi import Forbidden, NotFound

    await datasette.ensure_permission(action="view-instance", actor=request.actor)
    db = await _select_database(datasette, request)
    if db is None or not db.is_mutable:
        raise Forbidden("No writable database with store service tables")
    if request.method == "GET":
        return _json_response(
            datasette,
            {
                "ok": False,
                "error": "POST a JSON body with report_id",
                "status": 405,
            },
            405,
        )
    if request.headers.get("content-type", "").startswith("application/json"):
        payload = await request.json()
    else:
        payload = await request.post_vars()
    report_id = payload.get("report_id") or request.url_vars.get("report_id")
    if report_id is None:
        return _json_response(
            datasette,
            {"ok": False, "error": "report_id is required", "status": 400},
            400,
        )
    try:
        report_id = int(report_id)
    except (TypeError, ValueError):
        raise NotFound("Report not found")
    report = await db.execute_write_fn(
        lambda conn: reissue_report(
            conn,
            report_id,
            issued_at=payload.get("issued_at"),
            as_of=payload.get("as_of"),
            store_ids=payload.get("store_ids"),
        )
    )
    if report is None:
        raise NotFound("Report not found")
    return _json_response(datasette, report, 201)


async def store_service_days_import_view(request, datasette):
    """POST endpoint used by tests and operators to load a ledger dataset."""
    from datasette.utils.asgi import Forbidden

    await datasette.ensure_permission(action="view-instance", actor=request.actor)
    db = await _select_database(datasette, request)
    if db is None or not db.is_mutable:
        raise Forbidden("No writable database with store service tables")
    if request.method == "GET":
        return _json_response(
            datasette,
            {
                "ok": False,
                "error": "POST a JSON dataset",
                "status": 405,
            },
            405,
        )
    if request.headers.get("content-type", "").startswith("application/json"):
        payload = await request.json()
    else:
        payload = await request.post_vars()
    try:
        dataset = await db.execute_write_fn(lambda conn: _insert_dataset(conn, payload))
    except ValueError as exc:
        return _json_response(datasette, {"ok": False, "error": str(exc), "status": 400}, 400)
    return _json_response(
        datasette,
        {
            "ok": True,
            "stores": len(dataset.stores),
            "windows": len(dataset.windows),
            "closures": len(dataset.closures),
            "tickets": len(dataset.tickets),
            "receipts": len(dataset.receipts),
        },
        201,
    )


def _route_patterns():
    base = r"^/-/store-service-days"
    alias = r"^/store-service-days"
    suffixes = [
        r"(?:\.(?P<format>json))?$",
        r"/sample(?:\.(?P<format>json))?$",
        r"/reports(?:\.(?P<format>json))?$",
        r"/reports/(?P<report_id>[^/]+?)(?:\.(?P<format>json))?$",
        r"/compare(?:\.(?P<format>json))?$",
        r"/(?P<store_id>[^/]+)/(?P<month>[0-9]{4}-[0-9]{2})(?:\.(?P<format>json))?$",
    ]
    routes = []
    # POST-only handlers must come first: resolve_routes() uses the first
    # matching pattern, and a generic GET route for /issue would otherwise
    # swallow the POST.
    for prefix in (base, alias):
        for suffix in (
            (r"/issue(?:\.(?P<format>json))?$", store_service_days_issue_view),
            (r"/reissue(?:\.(?P<format>json))?$", store_service_days_reissue_view),
            (
                r"/reissue/(?P<report_id>[^/]+?)(?:\.(?P<format>json))?$",
                store_service_days_reissue_view,
            ),
            (r"/import(?:\.(?P<format>json))?$", store_service_days_import_view),
        ):
            routes.append((prefix + suffix[0], suffix[1]))
    for prefix in (base, alias):
        for suffix in suffixes:
            routes.append((prefix + suffix, store_service_days_view))
    return routes


def register_routes(datasette):
    return _route_patterns()


def menu_links(datasette, actor, request):
    config = _plugin_config(datasette)
    if not request or not config.get("menu_link"):
        return None
    return [
        {
            "href": datasette.urls.path("/-/store-service-days"),
            "label": "Store service days",
        }
    ]


def register_commands(cli):
    """No CLI command by default.

    Adding a top-level ``datasette`` subcommand would change the documented
    command list for every installation, so the report is exposed through
    the ``/-/store-service-days`` routes instead.
    """
    return None


# Mark the hooks explicitly. The module is loaded as a default plugin.
from datasette import hookimpl  # noqa: E402

register_routes = hookimpl(register_routes)
menu_links = hookimpl(menu_links)
