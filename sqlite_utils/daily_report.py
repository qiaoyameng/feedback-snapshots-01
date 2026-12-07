from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from .db import quote_identifier

if TYPE_CHECKING:
    from .db import Database


@dataclasses.dataclass(frozen=True)
class EventPartition:
    """
    One attached database partition that holds event facts.

    ``alias`` is a database attached to the connection, or ``None`` for the
    main database. The table holds one row per event revision and needs an
    index on ``time_column`` plus an index starting with ``(event_column,
    revision_column)`` in that order.

    Set ``scan_time_index=False`` for a partition that should only be probed
    by event number - an old partition with no history overlapping the
    reporting window, for example. Set ``min_time``/``max_time`` to the
    partition's known time range to avoid a time-index range probe.

    ``time_index`` and ``event_index`` can name the indexes explicitly. When
    left as ``None`` the best matching index is discovered with
    ``PRAGMA index_list``/``index_info``.
    """

    alias: str | None
    table: str = "events"
    event_column: str = "event_no"
    revision_column: str = "revision"
    time_column: str = "event_time"
    station_column: str = "station"
    amount_column: str = "amount"
    time_index: str | None = None
    event_index: str | None = None
    min_time: int | None = None
    max_time: int | None = None
    scan_time_index: bool = True

    def qualified_table(self) -> str:
        return _qualify(self.alias, self.table)


@dataclasses.dataclass(frozen=True)
class DailyReportQuery:
    """
    A compiled daily-report query. ``sql`` uses named placeholders and ``params``
    contains the values to bind when executing it.
    """

    sql: str
    params: dict[str, Any]


#: Shorter alias for ``EventPartition``.
Partition = EventPartition


def _column(identifier: str) -> str:
    return quote_identifier(identifier)


def _qualify(alias: str | None, name: str) -> str:
    if alias is None:
        return quote_identifier(name)
    return "{}.{}".format(quote_identifier(alias), quote_identifier(name))


def normalize_partition(partition: Any) -> EventPartition:
    """
    Turn a mapping, or a sequence of ``alias, table, ...`` values, into an
    ``EventPartition``. ``EventPartition`` instances are returned unchanged.
    """
    if isinstance(partition, EventPartition):
        return partition
    if isinstance(partition, Mapping):
        return EventPartition(**partition)
    if isinstance(partition, str):
        return EventPartition(alias=partition)
    if isinstance(partition, Sequence):
        values = list(partition)
        if not values:
            raise ValueError("empty partition specification")
        alias = values[0]
        table = values[1] if len(values) > 1 else "events"
        fields = dataclasses.fields(EventPartition)
        remaining = values[2:]
        if len(remaining) > len(fields) - 2:
            raise ValueError("too many partition values")
        kwargs = {"alias": alias, "table": table}
        for field, value in zip(fields[2:], remaining):
            kwargs[field.name] = value
        return EventPartition(**kwargs)
    raise TypeError("partition must be an EventPartition, mapping or sequence")


def _index_columns(
    db: Database, alias: str | None, index_name: str
) -> list[str]:
    schema = "" if alias is None else quote_identifier(alias) + "."
    rows = db.execute(
        f"PRAGMA {schema}index_info({quote_identifier(index_name)})"
    ).fetchall()
    return [row[2] for row in rows]


def _index_names(
    db: Database, alias: str | None, table: str
) -> list[tuple[str, list[str]]]:
    schema = "" if alias is None else quote_identifier(alias) + "."
    names = [
        row[1]
        for row in db.execute(
            f"PRAGMA {schema}index_list({quote_identifier(table)})"
        ).fetchall()
    ]
    return [(name, _index_columns(db, alias, name)) for name in names]


def _resolve_indexes(
    db: Database, partition: EventPartition
) -> tuple[str, str]:
    if partition.alias is not None and partition.alias == "temp":
        raise ValueError('alias "temp" is reserved and cannot be used')
    available = _index_names(db, partition.alias, partition.table)

    if partition.time_index is not None:
        columns = _index_columns(db, partition.alias, partition.time_index)
        if columns[:1] != [partition.time_column]:
            raise ValueError(
                "time_index {!r} must start with {!r}, found {}".format(
                    partition.time_index, partition.time_column, columns
                )
            )
        time_index = partition.time_index
    else:
        time_index = next(
            (
                name
                for name, columns in available
                if columns == [partition.time_column]
            ),
            None,
        ) or next(
            (
                name
                for name, columns in available
                if columns[:1] == [partition.time_column]
            ),
            None,
        )
        if time_index is None:
            raise ValueError(
                "no index on {!r}.{!r} for event_time range lookups".format(
                    partition.alias or "main", partition.table
                )
            )

    if partition.event_index is not None:
        columns = _index_columns(db, partition.alias, partition.event_index)
        if columns[:2] != [partition.event_column, partition.revision_column]:
            raise ValueError(
                "event_index {!r} must start with ({!r}, {!r}), found {}".format(
                    partition.event_index,
                    partition.event_column,
                    partition.revision_column,
                    columns,
                )
            )
        event_index = partition.event_index
    else:
        expected = [partition.event_column, partition.revision_column]
        event_index = next(
            (name for name, columns in available if columns[:2] == expected),
            None,
        )
        if event_index is None:
            raise ValueError(
                "no index on {!r}.{!r} starting with ({!r}, {!r}) for "
                "event-number lookups".format(
                    partition.alias or "main",
                    partition.table,
                    partition.event_column,
                    partition.revision_column,
                )
            )
    return time_index, event_index


def _validate_period(partition: EventPartition) -> None:
    for name in (
        "event_column",
        "revision_column",
        "time_column",
        "station_column",
        "amount_column",
    ):
        if not getattr(partition, name):
            raise ValueError(f"{name} is required")
    if partition.min_time is not None and partition.max_time is not None:
        if partition.min_time > partition.max_time:
            raise ValueError("min_time must not be greater than max_time")


def _overlap_from_metadata(
    partition: EventPartition, start: int, end: int
) -> bool | None:
    if partition.min_time is None and partition.max_time is None:
        return None
    if partition.min_time is None:
        return partition.max_time >= start  # type: ignore[operator]
    if partition.max_time is None:
        return partition.min_time < end
    return partition.min_time < end and partition.max_time >= start


def _has_time_range(
    db: Database,
    partition: EventPartition,
    time_index: str,
    start: int,
    end: int,
) -> bool:
    """
    Return True if the partition has a row with ``event_time`` in the window.

    The probe is an index range search against the partition's time index -
    it never reads the partition table.
    """
    table = partition.qualified_table()
    alias = quote_identifier("e")
    time_column = _column(partition.time_column)
    sql = (
        f"select exists(select 1 from {table} as {alias} "
        f"indexed by {quote_identifier(time_index)} "
        f"where {alias}.{time_column} >= :start "
        f"and {alias}.{time_column} < :end)"
    )
    return bool(db.execute(sql, {"start": start, "end": end}).fetchone()[0])


def compile_daily_report(
    *,
    db: Database,
    partitions: Sequence[EventPartition | Mapping[str, Any] | Sequence[Any]],
    start: int,
    end: int,
    revision: int,
    stations_table: str = "stations",
    station_column: str = "station",
    operating_column: str = "operating",
    operating_value: Any = 1,
    candidate_event_numbers: Iterable[int] = (),
    limit: int | None = None,
    offset: int = 0,
) -> DailyReportQuery:
    """
    Compile a daily report over facts in one or more event partitions.

    Event numbers with a revision in ``[start, end)`` in an overlapping
    partition are candidates, as are any explicit ``candidate_event_numbers``.
    Every partition is then probed for those event numbers using its
    event-number index. The latest fact at or below ``revision`` is selected
    before the window and station filters are applied. Totals include every
    operating station, with zero for stations with no matching facts.

    The returned SQL performs selection, aggregation, sorting and pagination
    entirely inside SQLite.
    """
    if start >= end:
        raise ValueError("start must be less than end")
    if revision < 0:
        raise ValueError("revision must be positive")
    if limit is not None and limit < 0:
        raise ValueError("limit must be positive or None")
    if offset < 0:
        raise ValueError("offset must be positive")
    normalized = [normalize_partition(partition) for partition in partitions]
    if not normalized:
        raise ValueError("at least one EventPartition is required")

    indexes = {}
    for partition in normalized:
        _validate_period(partition)
        indexes[id(partition)] = _resolve_indexes(db, partition)

    discover = []
    for partition in normalized:
        if not partition.scan_time_index:
            continue
        known = _overlap_from_metadata(partition, start, end)
        if known is None:
            known = _has_time_range(
                db, partition, indexes[id(partition)][0], start, end
            )
        if known:
            discover.append(partition)

    candidate_values = sorted({int(value) for value in candidate_event_numbers})

    candidate_parts = []
    for partition in discover:
        table = partition.qualified_table()
        alias = quote_identifier("e")
        candidate_parts.append(
            "SELECT DISTINCT {alias}.{event} FROM {table} AS {alias} "
            "INDEXED BY {time_index} WHERE {alias}.{time} >= :start "
            "AND {alias}.{time} < :end".format(
                alias=alias,
                event=_column(partition.event_column),
                table=table,
                time_index=quote_identifier(indexes[id(partition)][0]),
                time=_column(partition.time_column),
            )
        )
    candidate_parts.append("SELECT value FROM json_each(:candidate_event_numbers)")

    fact_parts = []
    for order, partition in enumerate(normalized):
        table = partition.qualified_table()
        alias = quote_identifier(f"p{order}")
        fact_parts.append(
            "SELECT {alias}.{event} AS event_no, "
            "{alias}.{revision} AS revision, "
            "{alias}.{time} AS event_time, "
            "{alias}.{station} AS station, "
            "{alias}.{amount} AS amount, "
            "{order} AS partition_order "
            "FROM candidates AS c CROSS JOIN {table} AS {alias} "
            "INDEXED BY {event_index} "
            "WHERE {alias}.{event} = c.value "
            "AND {alias}.{revision} <= :revision".format(
                alias=alias,
                event=_column(partition.event_column),
                revision=_column(partition.revision_column),
                time=_column(partition.time_column),
                station=_column(partition.station_column),
                amount=_column(partition.amount_column),
                order=order,
                table=table,
                event_index=quote_identifier(indexes[id(partition)][1]),
            )
        )

    if "." in stations_table:
        alias, table = stations_table.split(".", 1)
        stations = _qualify(alias, table)
    else:
        stations = _qualify(None, stations_table)
    station = _column(station_column)
    operating = _column(operating_column)

    sql = """
WITH candidates(value) AS (
    {candidates}
), facts(event_no, revision, event_time, station, amount, partition_order) AS (
    {facts}
), canonical_order AS (
    SELECT event_no, revision, max(partition_order) AS partition_order
    FROM facts
    GROUP BY event_no, revision
), canonical AS (
    SELECT f.event_no, f.revision,
        min(f.event_time) AS event_time,
        min(f.station) AS station,
        min(f.amount) AS amount
    FROM facts AS f
    JOIN canonical_order AS o
      ON o.event_no = f.event_no
     AND o.revision = f.revision
     AND o.partition_order = f.partition_order
    GROUP BY f.event_no, f.revision, f.partition_order
), latest AS (
    SELECT c.event_no, c.revision, c.event_time, c.station, c.amount
    FROM canonical AS c
    WHERE c.revision = (
        SELECT max(c2.revision)
        FROM canonical AS c2
        WHERE c2.event_no = c.event_no
    )
), windowed AS (
    SELECT event_no, revision, event_time, station, amount
    FROM latest
    WHERE event_time >= :start
      AND event_time < :end
), totals AS (
    SELECT s.{station} AS station, coalesce(sum(w.amount), 0) AS amount
    FROM {stations} AS s
    LEFT JOIN windowed AS w ON w.station = s.{station}
    WHERE s.{operating} = :operating_value
    GROUP BY s.{station}
)
SELECT station, amount
FROM totals
ORDER BY amount DESC, station ASC
LIMIT :limit OFFSET :offset
""".format(
        candidates="\n    UNION\n    ".join(candidate_parts),
        facts="\n    UNION ALL\n    ".join(fact_parts),
        stations=stations,
        station=station,
        operating=operating,
    )

    # SQLite's LIMIT -1 means "no upper bound", which allows offset-only paging
    params = {
        "start": start,
        "end": end,
        "revision": revision,
        "operating_value": operating_value,
        "candidate_event_numbers": json.dumps(candidate_values),
        "limit": -1 if limit is None else limit,
        "offset": offset,
    }
    return DailyReportQuery(sql=sql.strip(), params=params)


def daily_report_query(
    db: Database,
    *,
    partitions: Sequence[EventPartition | Mapping[str, Any] | Sequence[Any]],
    start: int,
    end: int,
    revision: int,
    **kwargs: Any,
) -> DailyReportQuery:
    "Compile the SQL and bound parameters for a daily report."
    return compile_daily_report(
        db=db,
        partitions=partitions,
        start=start,
        end=end,
        revision=revision,
        **kwargs,
    )


def daily_report(
    db: Database,
    *,
    partitions: Sequence[EventPartition | Mapping[str, Any] | Sequence[Any]],
    start: int,
    end: int,
    revision: int,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    "Execute a daily report and return the station totals for the current page."
    query = compile_daily_report(
        db=db,
        partitions=partitions,
        start=start,
        end=end,
        revision=revision,
        **kwargs,
    )
    return list(db.query(query.sql, query.params))
