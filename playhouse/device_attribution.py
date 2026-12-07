"""
Time-aware resolution of device-to-station attributions.

A device can have several attributions that are valid at the same instant.
Each attribution points at a station, and stations may hand work off to other
stations through transfer records.  This module resolves the attributions of a
batch of device events down to the station that is actually responsible for
each one *as of the event time*, and exposes that resolution through a single
set of rules shared by the daily report and the anomaly list.

Semantics:

* Attributions use half-open intervals: ``valid_from <= occurred_at`` and
  ``occurred_at < valid_to`` (``valid_to IS NULL`` means still open), so more
  than one attribution may be active at once.
* Transfers are followed per station using only records that were active and
  effective at the event time.  When several exist the latest one wins.
* Chains may span multiple hops.  A transfer to a missing destination is
  "dangling", a chain that revisits a station is a "cycle" and a terminal
  station that has been switched off is "inactive".
* When every active attribution of an event resolves to the same operating
  station the event is counted for that station exactly once, while every
  source attribution stays traceable.  Conflicting terminals, dangling
  transfers, cycles, inactive terminals and events without any attribution
  are reported as anomalies instead of being guessed at.

All queries are evaluated in the database: a batch of events is resolved with
a fixed number of SQL statements, no matter how many stations, attributions or
transfer hops are involved.
"""

from peewee import BooleanField
from peewee import Case
from peewee import CharField
from peewee import DateTimeField
from peewee import ForeignKeyField
from peewee import JOIN
from peewee import Model
from peewee import SqliteDatabase
from peewee import Value
from peewee import fn


# Per-source resolution statuses.
STATUS_OK = 'ok'
STATUS_CYCLE = 'cycle'
STATUS_DANGLING = 'dangling'
STATUS_INACTIVE = 'inactive'

# Per-event anomaly reasons.  ``resolved`` events are not anomalies.
REASON_RESOLVED = 'resolved'
REASON_UNASSIGNED = 'unassigned'
REASON_CONFLICT = 'conflict'
REASON_CYCLE = STATUS_CYCLE
REASON_DANGLING = STATUS_DANGLING
REASON_INACTIVE = STATUS_INACTIVE


class AttributionModel(Model):
    class Meta:
        database = SqliteDatabase(None)


class Station(AttributionModel):
    """A business station that may be switched off temporarily."""
    code = CharField(unique=True)
    active = BooleanField(default=True)


class Device(AttributionModel):
    """A physical or logical device that emits events."""
    code = CharField(unique=True)


class DeviceAttribution(AttributionModel):
    """
    Half-open attribution of a device to a station.

    ``valid_to`` is exclusive: an event at exactly ``valid_to`` is no longer
    covered by this row.
    """
    device = ForeignKeyField(Device, backref='attributions')
    station = ForeignKeyField(Station)
    valid_from = DateTimeField()
    valid_to = DateTimeField(null=True)


class StationTransfer(AttributionModel):
    """
    A hand-off from one station to another.

    ``to_station`` being null records that the source station's work has no
    declared destination.  Only active rows with ``effective_at`` at or before
    the event time participate, and the latest matching row wins.
    """
    from_station = ForeignKeyField(Station, backref='outgoing_transfers')
    to_station = ForeignKeyField(Station, null=True)
    effective_at = DateTimeField()
    active = BooleanField(default=True)


class DeviceEvent(AttributionModel):
    """A fact emitted by a device at a point in time."""
    device = ForeignKeyField(Device, backref='events')
    occurred_at = DateTimeField()
    code = CharField()


WALK_COLUMNS = ('event_id', 'event_time', 'attribution_id',
                'source_station_id', 'station_id', 'depth')
ROLLUP_COLUMNS = ('event_id', 'source_count', 'distinct_ok_terminals',
                  'cycle_count', 'dangling_count', 'inactive_count')


class AttributionResolver(object):
    """
    Builds the shared attribution-resolution queries.

    The resolver owns no connection and never loads the station network into
    application code: every public method returns a single SQL query built on
    a recursive common-table expression that walks the transfer graph in the
    database.
    """

    def __init__(self, station=Station, device=Device,
                 attribution=DeviceAttribution, transfer=StationTransfer,
                 event=DeviceEvent):
        self.Station = station
        self.Device = device
        self.Attribution = attribution
        self.Transfer = transfer
        self.Event = event

    @property
    def database(self):
        return self.Event._meta.database

    def _latest_transfer(self, station_expr, time_expr):
        transfer = self.Transfer.alias()
        return (transfer
                .select(transfer.id)
                .where((transfer.from_station == station_expr) &
                       (transfer.active == True) &
                       (transfer.effective_at <= time_expr))
                .order_by(transfer.effective_at.desc(), transfer.id.desc())
                .limit(1))

    def _build_ctes(self, event_ids):
        event = self.Event
        attribution = self.Attribution
        transfer = self.Transfer
        station = self.Station

        event_scope = (event
                       .select(event.id)
                       .where(event.id << list(event_ids)))

        # A walk longer than the number of stations must repeat a station,
        # which is the definition of a transfer cycle.
        station_count = station.select(fn.COUNT(station.id))

        # Seed one row per (event, attribution valid at the event time).
        seed = (attribution
                .select(event.id.alias('event_id'),
                        event.occurred_at.alias('event_time'),
                        attribution.id.alias('attribution_id'),
                        attribution.station.alias('source_station_id'),
                        attribution.station.alias('station_id'),
                        Value(0).alias('depth'))
                .join(event, on=(attribution.device == event.device))
                .where((event.id << event_scope) &
                       (attribution.valid_from <= event.occurred_at) &
                       (attribution.valid_to.is_null() |
                        (event.occurred_at < attribution.valid_to))))

        walk_base = seed.cte('walk', recursive=True, columns=WALK_COLUMNS)

        edge = self.Transfer.alias()
        next_edge = self._latest_transfer(walk_base.c.station_id,
                                          walk_base.c.event_time)
        recursive = (edge
                     .select(walk_base.c.event_id,
                             walk_base.c.event_time,
                             walk_base.c.attribution_id,
                             walk_base.c.source_station_id,
                             edge.to_station.alias('station_id'),
                             (walk_base.c.depth + 1).alias('depth'))
                     .join(walk_base, join_type=JOIN.CROSS)
                     .where((edge.id == next_edge) &
                            edge.to_station.is_null(False) &
                            (walk_base.c.depth < station_count)))
        walk = walk_base.union_all(recursive)

        # Keep the deepest row reached for every source attribution.
        row_number = fn.ROW_NUMBER().over(
            partition_by=[walk.c.event_id, walk.c.attribution_id],
            order_by=[walk.c.depth.desc()]).alias('rn')
        terminal = (walk
                    .select_from(walk.c.event_id,
                                 walk.c.event_time,
                                 walk.c.attribution_id,
                                 walk.c.source_station_id,
                                 walk.c.station_id,
                                 walk.c.depth,
                                 row_number)
                    .cte('terminal'))

        edge_transfer = transfer.alias()
        edge_exists = fn.EXISTS(
            edge_transfer
            .select(edge_transfer.id)
            .where((edge_transfer.from_station ==
                    terminal.c.station_id) &
                   (edge_transfer.active == True) &
                   (edge_transfer.effective_at <=
                    terminal.c.event_time)))
        terminal_station = station.alias()
        terminal_active = (terminal_station
                           .select(terminal_station.active)
                           .where(terminal_station.id ==
                                  terminal.c.station_id))
        status = Case(None, (
            (terminal.c.depth >= station_count, STATUS_CYCLE),
            (edge_exists, STATUS_DANGLING),
            (terminal_active == False, STATUS_INACTIVE),
        ), STATUS_OK).alias('status')

        classified = (terminal
                      .select_from(terminal.c.event_id,
                                   terminal.c.event_time,
                                   terminal.c.attribution_id,
                                   terminal.c.source_station_id,
                                   terminal.c.station_id.alias(
                                       'terminal_station_id'),
                                   terminal.c.depth,
                                   status)
                      .where(terminal.c.rn == 1)
                      .cte('classified'))

        ok_terminal = Case(None, (
            (classified.c.status == STATUS_OK,
             classified.c.terminal_station_id),
        ), None)

        def status_count(value):
            return fn.SUM(Case(None, (
                (classified.c.status == value, 1),
            ), 0))

        event_rollup = (classified
                        .select_from(
                            classified.c.event_id.alias('event_id'),
                            fn.COUNT(fn.DISTINCT(
                                classified.c.attribution_id))
                              .alias('source_count'),
                            fn.COUNT(fn.DISTINCT(ok_terminal))
                              .alias('distinct_ok_terminals'),
                            status_count(STATUS_CYCLE).alias('cycle_count'),
                            status_count(STATUS_DANGLING)
                              .alias('dangling_count'),
                            status_count(STATUS_INACTIVE)
                              .alias('inactive_count'))
                        .group_by(classified.c.event_id)
                        .cte('event_rollup'))

        # An event feeds the report only when it has exactly one operating
        # terminal and none of its sources ended in an abnormal state.
        resolved = (event_rollup
                    .select_from(event_rollup.c.event_id)
                    .where((event_rollup.c.distinct_ok_terminals == 1) &
                           (event_rollup.c.cycle_count == 0) &
                           (event_rollup.c.dangling_count == 0) &
                           (event_rollup.c.inactive_count == 0))
                    .cte('resolved'))

        return {
            'event_scope': event_scope,
            'walk': walk,
            'terminal': terminal,
            'classified': classified,
            'event_rollup': event_rollup,
            'resolved': resolved,
        }

    def resolve_attributions(self, event_ids):
        """
        One row per (event, source attribution) with its resolved terminal.

        This is the boundary view: every active attribution is listed with the
        station it started from, the station the transfer chain reached, the
        chain depth and its resolution status, so a receipt can still trace
        each of the sources that collapsed onto one terminal.
        """
        ctes = self._build_ctes(event_ids)
        classified = ctes['classified']
        return (classified
                .select_from(classified.c.event_id,
                             classified.c.event_time,
                             classified.c.attribution_id,
                             classified.c.source_station_id,
                             classified.c.terminal_station_id,
                             classified.c.depth,
                             classified.c.status)
                .with_cte(ctes['walk'], ctes['terminal'],
                          ctes['classified'])
                .order_by(classified.c.event_id,
                          classified.c.attribution_id))

    def daily_report(self, event_ids):
        """
        Report totals grouped by day and terminal station.

        Events are counted once per terminal even when several source
        attributions resolved there; ``source_count`` keeps the number of
        distinct source attributions that contributed.  Conflicted, cyclic,
        dangling, inactive and unassigned events are excluded here and surface
        through :meth:`anomalies` instead.
        """
        ctes = self._build_ctes(event_ids)
        classified = ctes['classified']
        resolved = ctes['resolved']
        day = self.database.truncate_date(
            'day', self.Event.occurred_at).alias('day')
        return (self.Event
                .select(day,
                        classified.c.terminal_station_id.alias('station_id'),
                        fn.COUNT(fn.DISTINCT(self.Event.id))
                          .alias('event_count'),
                        fn.COUNT(fn.DISTINCT(classified.c.attribution_id))
                          .alias('source_count'))
                .join(resolved, JOIN.INNER,
                      on=(self.Event.id == resolved.c.event_id))
                .join(classified, JOIN.INNER,
                      on=(classified.c.event_id == self.Event.id))
                .where(classified.c.status == STATUS_OK)
                .group_by(day, classified.c.terminal_station_id)
                .with_cte(ctes['walk'], ctes['terminal'],
                          ctes['classified'], ctes['event_rollup'],
                          ctes['resolved'])
                .order_by(day, classified.c.terminal_station_id))

    def anomalies(self, event_ids):
        """
        One row per event with the reason it cannot be settled cleanly.

        Events with no active attribution are kept by the outer join and get
        the ``unassigned`` reason.  The individual flag counts are returned as
        well so mixed cases stay fully explainable.
        """
        ctes = self._build_ctes(event_ids)
        rollup = ctes['event_rollup']
        event = self.Event.alias()
        reason = Case(None, (
            (rollup.c.event_id.is_null(), REASON_UNASSIGNED),
            (rollup.c.distinct_ok_terminals > 1, REASON_CONFLICT),
            (rollup.c.cycle_count > 0, REASON_CYCLE),
            (rollup.c.dangling_count > 0, REASON_DANGLING),
            (rollup.c.inactive_count > 0, REASON_INACTIVE),
        ), REASON_RESOLVED).alias('reason')
        is_anomaly = (rollup.c.event_id.is_null() |
                      (rollup.c.distinct_ok_terminals != 1) |
                      (rollup.c.cycle_count > 0) |
                      (rollup.c.dangling_count > 0) |
                      (rollup.c.inactive_count > 0))
        return (event
                .select(event.id.alias('event_id'),
                        event.code,
                        reason,
                        fn.COALESCE(rollup.c.source_count, 0)
                          .alias('source_count'),
                        fn.COALESCE(rollup.c.distinct_ok_terminals, 0)
                          .alias('distinct_ok_terminals'),
                        fn.COALESCE(rollup.c.cycle_count, 0)
                          .alias('cycle_count'),
                        fn.COALESCE(rollup.c.dangling_count, 0)
                          .alias('dangling_count'),
                        fn.COALESCE(rollup.c.inactive_count, 0)
                          .alias('inactive_count'))
                .join(rollup, JOIN.LEFT_OUTER,
                      on=(event.id == rollup.c.event_id))
                .where((event.id << ctes['event_scope']) & is_anomaly)
                .with_cte(ctes['walk'], ctes['terminal'],
                          ctes['classified'], ctes['event_rollup'])
                .order_by(event.id))

    def pending_events(self, event_ids):
        """
        The original event rows that still need manual handling.

        Returns unmodified :class:`DeviceEvent` instances for every event that
        is not cleanly resolved, i.e. anything other than a single, healthy
        terminal station.
        """
        ctes = self._build_ctes(event_ids)
        resolved_ids = ctes['resolved'].select_from(
            ctes['resolved'].c.event_id)
        return (self.Event
                .select()
                .where((self.Event.id << ctes['event_scope']) &
                       self.Event.id.not_in(resolved_ids))
                .with_cte(ctes['walk'], ctes['terminal'],
                          ctes['classified'], ctes['event_rollup'],
                          ctes['resolved'])
                .order_by(self.Event.id))
