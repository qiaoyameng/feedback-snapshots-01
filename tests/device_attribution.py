import datetime as dt

from .base import ModelTestCase

from playhouse.device_attribution import AttributionResolver
from playhouse.device_attribution import Device
from playhouse.device_attribution import DeviceAttribution
from playhouse.device_attribution import DeviceEvent
from playhouse.device_attribution import REASON_CONFLICT
from playhouse.device_attribution import REASON_CYCLE
from playhouse.device_attribution import REASON_DANGLING
from playhouse.device_attribution import REASON_INACTIVE
from playhouse.device_attribution import REASON_UNASSIGNED
from playhouse.device_attribution import Station
from playhouse.device_attribution import StationTransfer
from playhouse.device_attribution import STATUS_CYCLE
from playhouse.device_attribution import STATUS_DANGLING
from playhouse.device_attribution import STATUS_INACTIVE
from playhouse.device_attribution import STATUS_OK
from playhouse.test_utils import count_queries


class DeviceAttributionTestCase(ModelTestCase):
    requires = [Station, Device, DeviceAttribution, StationTransfer,
                DeviceEvent]

    def setUp(self):
        super(DeviceAttributionTestCase, self).setUp()
        self.resolver = AttributionResolver()
        self._build_network()

    def _t(self, hour, minute=0, day=8):
        return dt.datetime(2026, 12, day, hour, minute)

    def _build_network(self):
        # Stations.
        self.station = {}
        for code in ('A', 'B', 'C', 'D', 'X', 'Y', 'Z', 'W', 'I'):
            self.station[code] = Station.create(code=code)
        # Station I is switched off and can only be a dead terminal.
        station_i = self.station['I']
        station_i.active = False
        station_i.save()

        self.device = Device.create(code='DEV')
        self.device_two = Device.create(code='DEV2')
        self.device_three = Device.create(code='DEV3')
        self.device_four = Device.create(code='DEV4')

        # Main device: A is open-ended, B is open until 10:20 (exclusive).
        DeviceAttribution.create(device=self.device, station=self.station['A'],
                                 valid_from=self._t(9), valid_to=None)
        DeviceAttribution.create(device=self.device, station=self.station['B'],
                                 valid_from=self._t(9),
                                 valid_to=self._t(10, 20))

        # Transfer history as of each event time.
        StationTransfer.create(from_station=self.station['A'],
                               to_station=self.station['C'],
                               effective_at=self._t(9, 45))
        StationTransfer.create(from_station=self.station['B'],
                               to_station=self.station['C'],
                               effective_at=self._t(9, 45))
        StationTransfer.create(from_station=self.station['B'],
                               to_station=self.station['D'],
                               effective_at=self._t(10, 5))
        StationTransfer.create(from_station=self.station['D'],
                               to_station=self.station['B'],
                               effective_at=self._t(10, 10))

        # Multi-level hand-off X -> Y -> Z.
        StationTransfer.create(from_station=self.station['X'],
                               to_station=self.station['Y'],
                               effective_at=self._t(9, 30))
        StationTransfer.create(from_station=self.station['Y'],
                               to_station=self.station['Z'],
                               effective_at=self._t(9, 35))
        DeviceAttribution.create(device=self.device_two,
                                 station=self.station['X'],
                                 valid_from=self._t(9), valid_to=None)
        # W declares no destination at all.
        StationTransfer.create(from_station=self.station['W'],
                               to_station=None,
                               effective_at=self._t(9, 40))
        DeviceAttribution.create(device=self.device_two,
                                 station=self.station['W'],
                                 valid_from=self._t(9), valid_to=None)
        # Terminal on the switched-off station.
        DeviceAttribution.create(device=self.device_two,
                                 station=self.station['I'],
                                 valid_from=self._t(9), valid_to=None)

        # Half-open attribution [09:00, 10:00) for boundary checks.
        DeviceAttribution.create(device=self.device_four,
                                 station=self.station['C'],
                                 valid_from=self._t(9),
                                 valid_to=self._t(10))

        self.event = {}

        def add(device, when, code):
            self.event[code] = DeviceEvent.create(device=device,
                                                  occurred_at=when, code=code)

        add(self.device, self._t(10, 0), 'e1')
        add(self.device, self._t(10, 5), 'e2')
        add(self.device, self._t(10, 10), 'e3')
        add(self.device, self._t(10, 30), 'e4')
        add(self.device_two, self._t(10), 'e5')
        add(self.device_three, self._t(10), 'e6')
        add(self.device_four, self._t(9, 59), 'e7')
        add(self.device_four, self._t(10, 0), 'e8')
        add(self.device, self._t(10, 0, day=9), 'e9')

    def ids(self, *codes):
        return [self.event[code].id for code in codes]

    def sid(self, code):
        return self.station[code].id

    def resolve_map(self, *codes):
        rows = list(self.resolver.resolve_attributions(self.ids(*codes))
                    .dicts())
        return {(row['event_id'], row['attribution_id']): row
                for row in rows}

    def anomaly_map(self, *codes):
        return {row['code']: row
                for row in self.resolver.anomalies(self.ids(*codes)).dicts()}

    def test_parallel_attributions_share_one_terminal(self):
        # At 10:00 both A and B hand off to C through valid transfers.
        rows = list(self.resolver
                    .resolve_attributions(self.ids('e1'))
                    .dicts())
        self.assertEqual(len(rows), 2)
        self.assertEqual({row['terminal_station_id'] for row in rows},
                         {self.sid('C')})
        self.assertEqual({row['status'] for row in rows}, {STATUS_OK})
        # The receipt can still trace both source attributions.
        self.assertEqual({row['source_station_id'] for row in rows},
                         {self.sid('A'), self.sid('B')})

        # The daily report counts the event once for C but keeps both sources.
        report = list(self.resolver.daily_report(self.ids('e1')).dicts())
        self.assertEqual(len(report), 1)
        self.assertEqual(report[0]['station_id'], self.sid('C'))
        self.assertEqual(report[0]['event_count'], 1)
        self.assertEqual(report[0]['source_count'], 2)

    def test_diverging_terminals_are_conflicts(self):
        # From 10:05 B goes to D while A still resolves to C.
        rows = list(self.resolver.resolve_attributions(self.ids('e2'))
                    .dicts())
        terminals = {row['terminal_station_id'] for row in rows}
        self.assertEqual(terminals, {self.sid('C'), self.sid('D')})

        anomalies = self.anomaly_map('e2')
        self.assertEqual(anomalies['e2']['reason'], REASON_CONFLICT)
        self.assertEqual(anomalies['e2']['distinct_ok_terminals'], 2)

        # Conflicted events never reach the report.
        report = list(self.resolver.daily_report(self.ids('e2')).dicts())
        self.assertEqual(report, [])
        pending = [event.code for event in
                   self.resolver.pending_events(self.ids('e2'))]
        self.assertEqual(pending, ['e2'])

    def test_transfer_cycle_is_never_reassigned_to_another_branch(self):
        # At 10:10 D hands back to B: the B branch loops. A still reaches C.
        rows = list(self.resolver.resolve_attributions(self.ids('e3'))
                    .dicts())
        by_status = {}
        for row in rows:
            by_status[row['status']] = row
        self.assertEqual(by_status[STATUS_OK]['terminal_station_id'],
                         self.sid('C'))
        cyclic = by_status[STATUS_CYCLE]
        self.assertEqual(cyclic['source_station_id'], self.sid('B'))
        # The walk stopped once it had visited as many stations as exist.
        self.assertGreaterEqual(cyclic['depth'],
                                Station.select().count())

        anomalies = self.anomaly_map('e3')
        self.assertEqual(anomalies['e3']['reason'], REASON_CYCLE)
        # The healthy C branch must not absorb the cyclic event.
        report = list(self.resolver.daily_report(self.ids('e3')).dicts())
        self.assertEqual(report, [])

    def test_revoked_attribution_leaves_remaining_branch(self):
        # After B is revoked at 10:20 only the open-ended A attribution holds.
        rows = list(self.resolver.resolve_attributions(self.ids('e4'))
                    .dicts())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['source_station_id'], self.sid('A'))
        self.assertEqual(rows[0]['terminal_station_id'], self.sid('C'))
        self.assertEqual(rows[0]['status'], STATUS_OK)
        anomalies = self.anomaly_map('e4')
        self.assertNotIn('e4', anomalies)

    def test_half_open_interval_excludes_valid_to_instant(self):
        inside = list(self.resolver.resolve_attributions(self.ids('e7'))
                      .dicts())
        self.assertEqual(len(inside), 1)
        self.assertEqual(inside[0]['status'], STATUS_OK)
        # An event landing exactly on valid_to has no active attribution.
        self.assertEqual(list(self.resolver
                              .resolve_attributions(self.ids('e8'))), [])
        self.assertEqual(self.anomaly_map('e8')['e8']['reason'],
                         REASON_UNASSIGNED)

    def test_dangling_and_inactive_terminals_are_flagged(self):
        rows = list(self.resolver.resolve_attributions(self.ids('e5'))
                    .dicts())
        statuses = {row['source_station_id']: row['status'] for row in rows}
        self.assertEqual(statuses[self.sid('X')], STATUS_OK)
        self.assertEqual(statuses[self.sid('W')], STATUS_DANGLING)
        self.assertEqual(statuses[self.sid('I')], STATUS_INACTIVE)

        anomalies = self.anomaly_map('e5')
        self.assertEqual(anomalies['e5']['reason'], REASON_DANGLING)
        self.assertEqual(anomalies['e5']['dangling_count'], 1)
        self.assertEqual(anomalies['e5']['inactive_count'], 1)

    def test_multi_hop_chain_walks_to_final_station(self):
        rows = list(self.resolver.resolve_attributions(self.ids('e5'))
                    .dicts())
        x_branch = next(row for row in rows
                        if row['source_station_id'] == self.sid('X'))
        self.assertEqual(x_branch['terminal_station_id'], self.sid('Z'))
        self.assertEqual(x_branch['depth'], 2)

    def test_inactive_station_can_handoff_to_available_temp_station(self):
        dead = Station.create(code='Q')
        dead.active = False
        dead.save()
        temp = Station.create(code='T')
        device_five = Device.create(code='DEV5')
        DeviceAttribution.create(device=device_five, station=dead,
                                 valid_from=self._t(9), valid_to=None)
        StationTransfer.create(from_station=dead, to_station=temp,
                               effective_at=self._t(9, 30))
        event = DeviceEvent.create(device=device_five,
                                   occurred_at=self._t(10), code='e10')

        rows = list(self.resolver.resolve_attributions([event.id]).dicts())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['terminal_station_id'], temp.id)
        self.assertEqual(rows[0]['status'], STATUS_OK)
        self.assertEqual(list(self.resolver.anomalies([event.id])), [])
        report = list(self.resolver.daily_report([event.id]).dicts())
        self.assertEqual(report[0]['station_id'], temp.id)
        self.assertEqual(report[0]['event_count'], 1)

    def test_inactive_station_without_handoff_is_anomaly(self):
        dead = Station.create(code='Q2')
        dead.active = False
        dead.save()
        device_six = Device.create(code='DEV6')
        DeviceAttribution.create(device=device_six, station=dead,
                                 valid_from=self._t(9), valid_to=None)
        event = DeviceEvent.create(device=device_six,
                                   occurred_at=self._t(10), code='e11')
        rows = list(self.resolver.resolve_attributions([event.id]).dicts())
        self.assertEqual(rows[0]['status'], STATUS_INACTIVE)
        result = {row['code']: row
                  for row in self.resolver.anomalies([event.id]).dicts()}
        self.assertEqual(result['e11']['reason'], REASON_INACTIVE)

    def test_unassigned_event_is_reported_not_dropped(self):
        anomalies = self.anomaly_map('e6')
        self.assertEqual(anomalies['e6']['reason'], REASON_UNASSIGNED)
        self.assertEqual(anomalies['e6']['source_count'], 0)
        pending = [event.code for event in
                   self.resolver.pending_events(self.ids('e6'))]
        self.assertEqual(pending, ['e6'])

    def test_daily_report_groups_by_day_and_partitions_events(self):
        report = list(self.resolver
                      .daily_report(self.ids('e1', 'e2', 'e3', 'e4', 'e7',
                                             'e9'))
                      .dicts())
        day_one = next(row for row in report
                       if row['day'] == self._t(0))
        day_two = next(row for row in report
                       if row['day'] == self._t(0, day=9))
        # e1 and e4 settle on C the first day; e7 settles on C too.
        self.assertEqual(day_one['station_id'], self.sid('C'))
        self.assertEqual(day_one['event_count'], 3)
        self.assertEqual(day_two['station_id'], self.sid('C'))
        self.assertEqual(day_two['event_count'], 1)

        # Every queried event is either reported once or listed as an anomaly.
        all_codes = ['e1', 'e2', 'e3', 'e4', 'e5', 'e6', 'e7', 'e8', 'e9']
        reported_events = sum(row['event_count'] for row in
                              self.resolver.daily_report(
                                  self.ids(*all_codes)).dicts())
        anomaly_codes = set(self.anomaly_map(*all_codes))
        self.assertEqual(reported_events + len(anomaly_codes), len(all_codes))

    def test_pending_events_returns_original_rows(self):
        pending = self.resolver.pending_events(
            self.ids('e1', 'e2', 'e3', 'e4', 'e5', 'e6', 'e8'))
        self.assertIsInstance(pending[0], DeviceEvent)
        self.assertEqual(sorted(event.code for event in pending),
                         ['e2', 'e3', 'e5', 'e6', 'e8'])

    def test_history_is_always_read_at_event_time(self):
        # The same B attribution reaches C at 10:00 but D at 10:05.
        at_ten = self.resolve_map('e1')
        at_five = self.resolve_map('e2')
        b_attribution = DeviceAttribution.get(
            DeviceAttribution.station == self.sid('B'))
        self.assertEqual(at_ten[(self.event['e1'].id, b_attribution.id)]
                         ['terminal_station_id'], self.sid('C'))
        self.assertEqual(at_five[(self.event['e2'].id, b_attribution.id)]
                         ['terminal_station_id'], self.sid('D'))

    def test_each_output_is_a_single_query_independent_of_batch_size(self):
        single = self.ids('e1')
        batch = self.ids('e1', 'e2', 'e3', 'e4', 'e5', 'e6', 'e7', 'e8',
                         'e9')
        for build in (lambda: self.resolver.resolve_attributions(batch),
                      lambda: self.resolver.daily_report(batch),
                      lambda: self.resolver.anomalies(batch),
                      lambda: self.resolver.pending_events(batch)):
            with count_queries() as counter:
                list(build())
            self.assertEqual(counter.count, 1)

        with count_queries() as one:
            list(self.resolver.daily_report(single))
        with count_queries() as many:
            list(self.resolver.daily_report(batch))
        self.assertEqual(one.count, many.count)

    def test_empty_batch_runs_without_loading_the_network(self):
        self.assertEqual(list(self.resolver.resolve_attributions([])), [])
        self.assertEqual(list(self.resolver.daily_report([])), [])
        self.assertEqual(list(self.resolver.anomalies([])), [])
        self.assertEqual(list(self.resolver.pending_events([])), [])
        with count_queries() as counter:
            list(self.resolver.daily_report([]))
        self.assertEqual(counter.count, 1)
