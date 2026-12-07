import datetime
import unittest

from peewee import SqliteDatabase

from playhouse import shift_ledger


UTC = datetime.timezone.utc


class ShiftLedgerTestCase(unittest.TestCase):
    def setUp(self):
        self.db = SqliteDatabase(':memory:')
        shift_ledger.init(self.db)
        self.site = shift_ledger.ensure_site(
            'nyc', 'America/New_York', name='New York')
        self.rule = shift_ledger.add_shift_rule(
            self.site, '2026-01-01', '01:45')

    def tearDown(self):
        self.db.close()

    def _summary(self):
        return [(row['business_date'], row['business_date_basis'],
                 row['fact_count'], row['quantity'])
                for row in shift_ledger.summary(self.site)]

    def test_fallback_entries_split_by_actual_instant(self):
        before = shift_ledger.ingest_site_entry(
            self.site, '2026-11-01 01:30', utc_offset='-04:00',
            source_ref='before')
        after = shift_ledger.ingest_site_entry(
            self.site, '2026-11-01 01:30', utc_offset='-05:00',
            source_ref='after')

        self.assertEqual(before.actual_utc,
                         datetime.datetime(2026, 11, 1, 5, 30,
                                           tzinfo=UTC))
        self.assertEqual(after.actual_utc,
                         datetime.datetime(2026, 11, 1, 6, 30,
                                           tzinfo=UTC))
        self.assertEqual(before.business_date, datetime.date(2026, 10, 31))
        self.assertEqual(after.business_date, datetime.date(2026, 11, 1))
        self.assertEqual(before.business_date_basis,
                         shift_ledger.BASIS_RULE_BOUNDARY)
        self.assertEqual(before.shift_close_utc,
                         datetime.datetime(2026, 11, 1, 5, 45,
                                           tzinfo=UTC))

    def test_ambiguous_wall_clock_without_offset_is_pending(self):
        pending = shift_ledger.ingest_site_entry(
            self.site, '2026-11-01 01:30', source_ref='unknown')

        self.assertEqual(pending.status, shift_ledger.STATUS_PENDING)
        self.assertEqual(pending.pending_reason,
                         shift_ledger.PENDING_AMBIGUOUS_WALL_CLOCK)
        self.assertIsNone(pending.actual_utc)
        self.assertIsNone(pending.business_date)
        self.assertEqual([item.id for item in
                          shift_ledger.pending_items(self.site)],
                         [pending.id])

        evidence = shift_ledger.basis_evidence(pending)
        self.assertEqual(evidence['source_precision'],
                         shift_ledger.PRECISION_MINUTE)
        self.assertEqual(
            [candidate['offset'] for candidate in
             evidence['candidate_instants']],
            ['-04:00', '-05:00'])

        # Unresolved entries never enter the active summary.
        self.assertEqual(self._summary(), [])

    def test_csv_business_date_is_not_recomputed(self):
        csv_fact, = shift_ledger.ingest_csv_rows([
            {'business_date': '2026-11-01', 'quantity': '3',
             'source_ref': 'legacy'}])
        entry = shift_ledger.ingest_site_entry(
            self.site, '2026-11-01 01:30', utc_offset='-05:00',
            source_ref='after')

        self.assertEqual(csv_fact.source_precision,
                         shift_ledger.PRECISION_DAY)
        self.assertEqual(csv_fact.business_date_basis,
                         shift_ledger.BASIS_CSV_BUSINESS_DATE)
        self.assertEqual(csv_fact.business_date, datetime.date(2026, 11, 1))
        self.assertIsNone(csv_fact.actual_utc)

        rule, changes = shift_ledger.revise_shift_rule(
            self.site, '2026-11-01', '02:15', note='late revision')

        self.assertEqual([change['source_ref'] for change in changes],
                         ['after'])
        csv_fact = shift_ledger.TimeFact.get_by_id(csv_fact.id)
        self.assertEqual(csv_fact.business_date,
                         datetime.date(2026, 11, 1))
        self.assertEqual(csv_fact.business_date_basis,
                         shift_ledger.BASIS_CSV_BUSINESS_DATE)
        self.assertEqual(shift_ledger.legacy_report(),
                         [{'business_date': datetime.date(2026, 11, 1),
                           'fact_count': 1, 'quantity': 3}])
        self.assertEqual(shift_ledger.legacy_report(self.site),
                         [{'business_date': datetime.date(2026, 11, 1),
                           'fact_count': 1, 'quantity': 3}])

    def test_retroactive_boundary_moves_affected_facts(self):
        before = shift_ledger.ingest_site_entry(
            self.site, '2026-11-01 01:30', utc_offset='-04:00',
            source_ref='before')
        after = shift_ledger.ingest_site_entry(
            self.site, '2026-11-01 01:30', utc_offset='-05:00',
            source_ref='after')
        untouched = shift_ledger.ingest_site_entry(
            self.site, '2026-10-30 03:00', utc_offset='-04:00',
            source_ref='untouched')
        affected_next = shift_ledger.ingest_site_entry(
            self.site, '2026-11-02 03:00', utc_offset='-05:00',
            source_ref='next-day')

        rule, changes = shift_ledger.revise_shift_rule(
            self.site, '2026-11-01', '02:15', note='boundary only')

        self.assertEqual(rule.boundary_local, datetime.time(2, 15))
        self.assertEqual(rule.tz_name, 'America/New_York')
        self.assertEqual(set(change['source_ref'] for change in changes),
                         set(['before', 'after', 'next-day']))

        before = shift_ledger.TimeFact.get_by_id(before.id)
        after = shift_ledger.TimeFact.get_by_id(after.id)
        untouched = shift_ledger.TimeFact.get_by_id(untouched.id)
        affected_next = shift_ledger.TimeFact.get_by_id(affected_next.id)

        self.assertEqual(before.actual_utc,
                         datetime.datetime(2026, 11, 1, 5, 30,
                                           tzinfo=UTC))
        self.assertEqual(after.actual_utc,
                         datetime.datetime(2026, 11, 1, 6, 30,
                                           tzinfo=UTC))
        self.assertEqual(before.business_date, datetime.date(2026, 10, 31))
        self.assertEqual(after.business_date, datetime.date(2026, 10, 31))
        self.assertEqual(before.business_date_basis,
                         shift_ledger.BASIS_RULE_BOUNDARY)
        self.assertEqual(before.shift_close_utc,
                         datetime.datetime(2026, 11, 1, 7, 15,
                                           tzinfo=UTC))
        self.assertEqual(before.shift_close_rule.version, 2)
        self.assertEqual(untouched.business_date,
                         datetime.date(2026, 10, 30))
        self.assertEqual(untouched.shift_rule.version, 1)
        self.assertEqual(untouched.shift_close_rule.version, 1)
        self.assertEqual(affected_next.business_date,
                         datetime.date(2026, 11, 2))
        self.assertEqual(affected_next.shift_open_utc,
                         datetime.datetime(2026, 11, 2, 7, 15,
                                           tzinfo=UTC))

        self.assertEqual(self._summary(), [
            (datetime.date(2026, 10, 30),
             shift_ledger.BASIS_RULE_BOUNDARY, 1, 1),
            (datetime.date(2026, 10, 31),
             shift_ledger.BASIS_RULE_BOUNDARY, 2, 2),
            (datetime.date(2026, 11, 2),
             shift_ledger.BASIS_RULE_BOUNDARY, 1, 1)])

    def test_rejected_revision_changes_timezone(self):
        self.assertRaises(ValueError, shift_ledger.revise_shift_rule,
                          self.site, '2026-11-01', '02:15',
                          tz_name='America/Chicago')

    def test_confirmed_business_date_is_excluded_from_recompute(self):
        pending = shift_ledger.ingest_site_entry(
            self.site, '2026-11-01 01:30', source_ref='reviewed')
        shift_ledger.confirm_fact(
            pending, business_date='2026-11-01', note='manual review')

        pending = shift_ledger.TimeFact.get_by_id(pending.id)
        self.assertEqual(pending.status, shift_ledger.STATUS_ACTIVE)
        self.assertEqual(pending.business_date_basis,
                         shift_ledger.BASIS_CONFIRMED_BUSINESS_DATE)
        self.assertIsNone(pending.shift_rule)

        rule, changes = shift_ledger.revise_shift_rule(
            self.site, '2026-11-01', '02:15')
        self.assertEqual(changes, [])
        pending = shift_ledger.TimeFact.get_by_id(pending.id)
        self.assertEqual(pending.business_date, datetime.date(2026, 11, 1))
        self.assertEqual(pending.business_date_basis,
                         shift_ledger.BASIS_CONFIRMED_BUSINESS_DATE)

    def test_confirmed_offset_places_entry(self):
        pending = shift_ledger.ingest_site_entry(
            self.site, '2026-11-01 01:30', source_ref='late-offset')
        rule, changes = shift_ledger.revise_shift_rule(
            self.site, '2026-11-01', '02:15')

        shift_ledger.confirm_fact(pending, utc_offset='-05:00')

        pending = shift_ledger.TimeFact.get_by_id(pending.id)
        self.assertEqual(pending.actual_utc,
                         datetime.datetime(2026, 11, 1, 6, 30,
                                           tzinfo=UTC))
        self.assertEqual(pending.business_date, datetime.date(2026, 10, 31))
        self.assertEqual(pending.business_date_basis,
                         shift_ledger.BASIS_RULE_BOUNDARY)
        self.assertEqual(pending.shift_close_rule.version, 2)
        resolution = pending.resolutions.order_by(
            shift_ledger.FactResolution.id).get()
        self.assertEqual(resolution.kind, 'utc_offset')
        self.assertEqual(resolution.utc_offset_minutes, -300)

    def test_offset_must_describe_wall_clock(self):
        self.assertRaises(ValueError, shift_ledger.ingest_site_entry,
                          self.site, '2026-11-01 01:30', utc_offset='-06:00')
        self.assertRaises(ValueError, shift_ledger.ingest_site_entry,
                          self.site, '2026-11-01T01:30:00-04:00',
                          utc_offset='-05:00')

    def test_nonexistent_wall_clock_is_pending(self):
        pending = shift_ledger.ingest_site_entry(
            self.site, '2026-03-08 02:30')
        self.assertEqual(pending.status, shift_ledger.STATUS_PENDING)
        self.assertEqual(pending.pending_reason,
                         shift_ledger.PENDING_NONEXISTENT_WALL_CLOCK)

    def test_spring_forward_boundary_uses_first_valid_minute(self):
        shift_ledger.add_shift_rule(self.site, '2026-03-08', '02:30')
        rule, open_utc, close_utc, close_rule = shift_ledger.shift_window(
            self.site, '2026-03-08')
        self.assertEqual(open_utc, datetime.datetime(2026, 3, 8, 7, 0,
                                                     tzinfo=UTC))
        self.assertEqual(rule.boundary_local, datetime.time(2, 30))

    def test_precision_is_preserved(self):
        fact = shift_ledger.ingest_site_entry(
            self.site, '2026-11-02 03:00:15.250',
            utc_offset='-05:00')
        evidence = shift_ledger.basis_evidence(fact)
        self.assertEqual(evidence['source_precision'],
                         shift_ledger.PRECISION_MICROSECOND)
        self.assertEqual(evidence['actual_precision'],
                         shift_ledger.PRECISION_MICROSECOND)
        self.assertEqual(evidence['actual_utc'].microsecond, 250000)

    def test_csv_text_and_path_input(self):
        facts = shift_ledger.ingest_csv(
            'business_date,quantity,source_ref\n'
            '2026-10-31,2,a\n'
            '2026-11-01,1,b\n')
        self.assertEqual(len(facts), 2)
        report = shift_ledger.legacy_report()
        self.assertEqual(report, [
            {'business_date': datetime.date(2026, 10, 31),
             'fact_count': 1, 'quantity': 2},
            {'business_date': datetime.date(2026, 11, 1),
             'fact_count': 1, 'quantity': 1}])

    def test_revision_reaches_facts_after_effective_date(self):
        later = shift_ledger.ingest_site_entry(
            self.site, '2026-11-10 03:00', utc_offset='-05:00',
            source_ref='later')
        earlier = shift_ledger.ingest_site_entry(
            self.site, '2026-10-15 03:00', utc_offset='-04:00',
            source_ref='earlier')

        rule, changes = shift_ledger.revise_shift_rule(
            self.site, '2026-11-01', '02:15')

        self.assertEqual([c['source_ref'] for c in changes], ['later'])
        later = shift_ledger.TimeFact.get_by_id(later.id)
        earlier = shift_ledger.TimeFact.get_by_id(earlier.id)
        self.assertEqual(later.shift_rule.version, 2)
        self.assertEqual(later.shift_open_utc,
                         datetime.datetime(2026, 11, 10, 7, 15,
                                           tzinfo=UTC))
        self.assertEqual(later.business_date, datetime.date(2026, 11, 10))
        self.assertEqual(earlier.shift_rule.version, 1)
        self.assertEqual(earlier.business_date, datetime.date(2026, 10, 15))

    def test_audit_trail(self):
        shift_ledger.ingest_site_entry(
            self.site, '2026-11-01 01:30', utc_offset='-05:00',
            source_ref='audited')
        shift_ledger.revise_shift_rule(self.site, '2026-11-01', '02:15')
        events = [event.event for event in
                  shift_ledger.audit_events(self.site)]
        self.assertEqual(events,
                         ['add_shift_rule', 'ingest_site_entry',
                          'add_shift_rule', 'recompute', 'rule_revision'])


if __name__ == '__main__':
    unittest.main()
