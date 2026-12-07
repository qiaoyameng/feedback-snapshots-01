"""Fall-back day walkthrough for playhouse.shift_ledger.

Run from the repository root:

    python examples/shift_ledger_fallback.py

The example seeds a New York site whose shift opens at 01:45 local time, then
submits the acceptance case: two 01:30 wall clocks distinguished only by their
UTC offset, one 01:30 wall clock with no offset, and a legacy CSV that carries
a business date.  It prints the initial state, applies a retrospective boundary
revision, confirms the unknown entry, and prints the final state.
"""

import datetime

from peewee import SqliteDatabase

from playhouse import shift_ledger as sl


DATE = datetime.date(2026, 11, 1)
CSV_TEXT = 'business_date,quantity,source_ref\n2026-11-01,1,legacy-csv\n'


def show(title, facts):
    print(title)
    for fact in facts:
        print('  %-17s %-7s %-25s %s' % (
            fact.source_ref,
            fact.status,
            fact.actual_utc,
            fact.business_date))
    print()


def main():
    db = sl.init(SqliteDatabase(':memory:'))
    site = sl.ensure_site('nyc', 'America/New_York')
    sl.add_shift_rule(site, '2026-01-01', '01:45')

    before = sl.ingest_site_entry(
        site, '2026-11-01 01:30', utc_offset='-04:00', source_ref='01:30-0400')
    after = sl.ingest_site_entry(
        site, '2026-11-01 01:30', utc_offset='-05:00', source_ref='01:30-0500')
    unknown = sl.ingest_site_entry(
        site, '2026-11-01 01:30', source_ref='01:30-unoffset')
    sl.ingest_csv(CSV_TEXT)

    show('Initial actual rows:', sl.actual_rows(site))
    print('Initial summary:', [(row['business_date'],
                                row['business_date_basis'],
                                row['fact_count'])
                               for row in sl.summary(site)])
    print('Legacy report:', sl.legacy_report())
    print()

    rule, changes = sl.revise_shift_rule(
        site, '2026-11-01', '02:15', note='late boundary correction')
    print('Revision %s boundary %s, changed %s facts.' % (
        rule.version, rule.boundary_local, len(changes)))
    for change in changes:
        print('  %-10s %s -> %s' % (
            change['source_ref'],
            change['old_business_date'],
            change['new_business_date']))
    print()

    show('Actual rows after revision:', sl.actual_rows(site))
    print('Summary after revision:', [(row['business_date'],
                                       row['business_date_basis'],
                                       row['fact_count'])
                                      for row in sl.summary(site)])
    print('Legacy report after revision:', sl.legacy_report())
    print()

    sl.confirm_fact(unknown, utc_offset='-05:00', note='offset confirmed')
    show('Actual rows after confirmation:', sl.actual_rows(site))
    print('Final summary:', [(row['business_date'],
                              row['business_date_basis'],
                              row['fact_count'])
                             for row in sl.summary(site)])
    print('Final legacy report:', sl.legacy_report())
    print()
    print('Evidence for the confirmed entry:')
    evidence = sl.basis_evidence(unknown)
    for key in ('raw_local', 'utc_offset', 'actual_utc', 'source_precision',
                'actual_precision', 'business_date', 'business_date_basis',
                'shift_open_utc', 'shift_close_utc'):
        print('  %-22s %s' % (key, evidence[key]))
    print('  %-22s %s' % ('open rule', evidence['rule']['boundary_local']))
    print('  %-22s %s' % ('close rule',
                          evidence['shift_close_rule']['boundary_local']))

    assert before.business_date == datetime.date(2026, 10, 31)
    assert after.business_date == datetime.date(2026, 11, 1)
    assert unknown.business_date == datetime.date(2026, 10, 31)
    assert sl.legacy_report() == [{
        'business_date': DATE, 'fact_count': 1, 'quantity': 1}]
    assert (before.actual_utc, after.actual_utc) == (
        datetime.datetime(2026, 11, 1, 5, 30, tzinfo=datetime.timezone.utc),
        datetime.datetime(2026, 11, 1, 6, 30, tzinfo=datetime.timezone.utc))
    db.close()


if __name__ == '__main__':
    main()
