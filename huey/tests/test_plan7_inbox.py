"""Acceptance tests for the plan-7 monthly regional inbox.

These tests exercise the real Huey execution/result path (immediate
MemoryHuey and durable SqliteHuey) and pin down the scenario invariants:

* task identity is the full ``(plan, month, region, scope)`` parameter set;
* the old north scope's legal empty result is real and reopenable but does
  not speak for the expanded scope;
* unchanged south results are reused and never re-invoked;
* a current publication appears only after the expanded north scope
  confirms its two records;
* a continuation in the readable-result / unconfirmed-publication gap only
  commits the pending publication and is idempotent;
* last month's nine north records stay isolated by month.
"""

import json

import pytest

from huey.api import SqliteHuey
from huey.contrib.plan7 import (
    KIND_LATE,
    NORTH,
    SOUTH,
    SCOPE_EXPANDED,
    SCOPE_ORIGINAL,
    SCOPE_STANDARD,
    Slot,
    Plan7Inbox,
    RegionRef,
    story_record_source,
    main as plan7_main,
    region_task_id,
    parse_region_task_id,
)


def make_inbox(source=None, huey=None, state_path=None):
    return Plan7Inbox(huey=huey, state_path=state_path,
                      source=source or story_record_source())


def stage_gap(inbox):
    """Drive the narrative up to the exact handover gap: the expanded north
    Huey result (2 records) is readable but no publication exists."""
    inbox.run_region('2026-11', NORTH, SCOPE_ORIGINAL)
    inbox.run_region('2026-12', SOUTH, SCOPE_STANDARD)
    inbox.run_region('2026-12', NORTH, SCOPE_ORIGINAL)
    inbox.define_edition(
        '2026-12', 1,
        [Slot(SOUTH, SCOPE_STANDARD),
         Slot(NORTH, SCOPE_ORIGINAL, expected_count=0)],
        current=False, note='original north scope')
    inbox.define_edition(
        '2026-12', 2,
        [Slot(SOUTH, SCOPE_STANDARD),
         Slot(NORTH, SCOPE_EXPANDED, expected_count=2)],
        current=True, note='operations expanded only this month north')
    inbox.receive('2026-12', NORTH, SCOPE_ORIGINAL, kind=KIND_LATE,
                  declared_count=0, note='late old empty result still plan 7')
    inbox.run_region('2026-12', NORTH, SCOPE_EXPANDED)


def test_task_id_is_derived_from_full_real_parameters():
    assert region_task_id('2026-12', NORTH, SCOPE_EXPANDED) == \
        'plan7:7:2026-12:north:expanded'
    ref = RegionRef('2026-12', NORTH, SCOPE_EXPANDED)
    assert ref.task_id == 'plan7:7:2026-12:north:expanded'
    assert parse_region_task_id(ref.task_id) == ref

    old = RegionRef('2026-12', NORTH, SCOPE_ORIGINAL)
    last_month = RegionRef('2026-11', NORTH, SCOPE_ORIGINAL)
    south = RegionRef('2026-12', SOUTH, SCOPE_STANDARD)
    assert len({ref.task_id, old.task_id, last_month.task_id,
                south.task_id}) == 4

    with pytest.raises(ValueError):
        RegionRef('2026-12-01', NORTH, SCOPE_ORIGINAL)
    with pytest.raises(ValueError):
        parse_region_task_id('something-else')


def test_empty_old_scope_is_a_real_stored_huey_result():
    inbox = make_inbox()
    outcome = inbox.run_region('2026-12', NORTH, SCOPE_ORIGINAL)

    assert outcome['invoked'] is True
    assert outcome['reused'] is False
    assert outcome['observation']['present'] is True
    assert outcome['observation']['count'] == 0
    assert outcome['observation']['records'] == []

    present, value = inbox.peek_task_result(
        'plan7:7:2026-12:north:original')
    assert present is True
    assert value == []

    verification = inbox.verify('2026-12', NORTH, SCOPE_ORIGINAL,
                                declared_count=0)
    assert verification.ok is True
    assert verification.observed_count == 0


def test_unchanged_parameters_reuse_huey_result_without_reinvoke():
    source = story_record_source()
    inbox = make_inbox(source=source)

    first = inbox.run_region('2026-12', SOUTH, SCOPE_STANDARD)
    second = inbox.run_region('2026-12', SOUTH, SCOPE_STANDARD)

    assert first['invoked'] is True
    assert second['reused'] is True
    assert second['observation']['count'] == 5
    assert source.call_count('2026-12', SOUTH, SCOPE_STANDARD) == 1
    region_state = inbox.state.get_region(
        RegionRef('2026-12', SOUTH, SCOPE_STANDARD))
    assert region_state['invocations'] == 1


def test_old_empty_scope_does_not_prove_expanded_scope_is_empty():
    inbox = make_inbox()

    old = inbox.run_region('2026-12', NORTH, SCOPE_ORIGINAL)
    new = inbox.run_region('2026-12', NORTH, SCOPE_EXPANDED)

    assert old['task_id'] != new['task_id']
    assert old['observation']['count'] == 0
    assert new['observation']['count'] == 2

    # A claim that the expanded scope is also zero is rejected by the
    # real Huey result stored under the expanded parameter identity.
    verification = inbox.verify('2026-12', NORTH, SCOPE_EXPANDED,
                                declared_count=0)
    assert verification.ok is False
    assert verification.observed_count == 2
    assert any('declared count 0' in reason for reason in verification.reasons)


def test_last_month_nine_records_reopen_with_month_and_parameters():
    source = story_record_source()
    inbox = make_inbox(source=source)

    inbox.run_region('2026-11', NORTH, SCOPE_ORIGINAL)
    reopened = inbox.reopen('2026-11', NORTH, SCOPE_ORIGINAL)

    assert reopened['task_id'] == 'plan7:7:2026-11:north:original'
    assert reopened['present'] is True
    assert reopened['count'] == 9
    assert len(reopened['records']) == 9
    assert source.call_count('2026-11', NORTH, SCOPE_ORIGINAL) == 1

    # Reopening is a non-destructive read; it does not re-run the task.
    again = inbox.reopen('2026-11', NORTH, SCOPE_ORIGINAL)
    assert again['count'] == 9
    assert source.call_count('2026-11', NORTH, SCOPE_ORIGINAL) == 1


def test_wrong_receipt_claim_is_rejected_but_huey_remains_gate_truth():
    inbox = make_inbox()
    inbox.define_edition('2026-12', 2, [
        Slot(NORTH, SCOPE_EXPANDED, expected_count=2)], current=True)
    inbox.run_region('2026-12', NORTH, SCOPE_EXPANDED)

    # A paper claim of three cannot be confirmed by the real Huey result of 2.
    bad = inbox.receive('2026-12', NORTH, SCOPE_EXPANDED,
                        declared_count=3, note='wrong paper count')
    assert bad.verified is False
    assert bad.verification.ok is False
    assert any('declared count 3' in reason
               for reason in bad.verification.reasons)

    # The corrected receipt matches the real Huey result.
    good = inbox.receive('2026-12', NORTH, SCOPE_EXPANDED,
                         kind='correction', declared_count=2,
                         note='corrected to the two confirmed records')
    assert good.verified is True

    # Publication is gated on the verified Huey observation (2), never on
    # the rejected paper declaration (3).
    publication = inbox.publish('2026-12')
    assert publication.publication_id == 'P7-2026-12-v2'
    slot = publication.slots[0]
    assert slot['count'] == 2
    assert len(slot['records']) == 2
    assert inbox.current_publication('2026-12') is not None


def test_publication_blocks_when_real_huey_count_breaks_slot_expectation():
    inbox = make_inbox()
    inbox.define_edition('2026-12', 2, [
        Slot(NORTH, SCOPE_EXPANDED, expected_count=9)], current=True)
    inbox.run_region('2026-12', NORTH, SCOPE_EXPANDED)

    blocked = inbox.publish('2026-12', raise_on_blocked=False)
    assert blocked is None
    assert inbox.current_publication('2026-12') is None
    event = inbox.state.list_events('2026-12')[-1]
    assert event['event_type'] == 'publication_blocked'
    assert any('expected 9' in reason for reason in event['payload']['reasons'])


def test_publication_gate_waits_for_every_verified_slot():
    inbox = make_inbox()
    inbox.define_edition('2026-12', 1, [
        Slot(SOUTH, SCOPE_STANDARD),
        Slot(NORTH, SCOPE_EXPANDED, expected_count=2)], current=True)

    assert inbox.publish('2026-12', raise_on_blocked=False) is None

    inbox.run_region('2026-12', SOUTH, SCOPE_STANDARD)
    inbox.run_region('2026-12', NORTH, SCOPE_EXPANDED)

    publication = inbox.publish('2026-12')
    assert publication.publication_id == 'P7-2026-12-v1'
    assert publication.already_active is False
    assert inbox.current_publication('2026-12')['publication_id'] == \
        'P7-2026-12-v1'

    # Publishing again is idempotent and does not insert a second version.
    again = inbox.publish('2026-12')
    assert again.already_active is True
    row_count = inbox.state._conn.execute(
        'select count(*) from publications where month = ?',
        ('2026-12',)).fetchone()[0]
    assert row_count == 1


def test_resume_in_gap_completes_only_pending_publication():
    source = story_record_source()
    inbox = make_inbox(source=source)
    stage_gap(inbox)

    assert inbox.current_publication('2026-12') is None
    board_gap = inbox.duty_board('2026-12')
    gap_row = next(row for row in board_gap
                   if row['region'] == NORTH and
                   row['scope'] == SCOPE_EXPANDED)
    assert gap_row['status'] == 'ready_unpublished'
    assert gap_row['completed'] is False

    legacy = inbox.legacy_name_only_status('2026-12')
    assert legacy['completed'] is True

    counts_before = dict(source.calls)
    report = inbox.resume('2026-12')

    assert report['publication_id'] == 'P7-2026-12-v2'
    assert report['already_published'] is False
    assert report['fetched'] == []
    reused = {(item['region'], item['scope']): item['count']
              for item in report['reused']}
    assert reused == {(SOUTH, SCOPE_STANDARD): 5,
                      (NORTH, SCOPE_EXPANDED): 2}

    # No region task/source was re-invoked by the continuation.
    assert source.calls == counts_before
    assert source.total_calls == 4
    assert source.call_count('2026-12', SOUTH, SCOPE_STANDARD) == 1
    assert source.call_count('2026-12', NORTH, SCOPE_ORIGINAL) == 1
    assert source.call_count('2026-11', NORTH, SCOPE_ORIGINAL) == 1
    assert source.call_count('2026-12', NORTH, SCOPE_EXPANDED) == 1

    publication = inbox.current_publication('2026-12')
    scopes = {(slot['region'], slot['scope']): slot['count']
              for slot in publication['payload']['slots']}
    assert scopes == {(SOUTH, SCOPE_STANDARD): 5,
                      (NORTH, SCOPE_EXPANDED): 2}
    assert all(slot['task_id'].startswith('plan7:7:2026-12:')
               for slot in publication['payload']['slots'])

    # Both old-scope results remain reopenable with their own months.
    assert inbox.reopen('2026-11', NORTH, SCOPE_ORIGINAL)['count'] == 9
    old_empty = inbox.reopen('2026-12', NORTH, SCOPE_ORIGINAL)
    assert old_empty['count'] == 0 and old_empty['records'] == []

    # A second continuation is a no-op replay.
    second = inbox.resume('2026-12')
    assert second['already_published'] is True
    assert source.total_calls == 4
    pub_rows = inbox.state._conn.execute(
        'select count(*) from publications where month = ?',
        ('2026-12',)).fetchone()[0]
    assert pub_rows == 1

    board_after = inbox.duty_board('2026-12')
    new_row = next(row for row in board_after
                   if row['region'] == NORTH and
                   row['scope'] == SCOPE_EXPANDED)
    assert new_row['status'] == 'published'
    assert new_row['completed'] is True
    assert new_row['publication_id'] == 'P7-2026-12-v2'
    inbox.close()


def test_cross_process_continuation_uses_persisted_huey_results(tmp_path):
    huey_db = str(tmp_path / 'huey-results.db')
    state_db = str(tmp_path / 'plan7-state.sqlite')
    source = story_record_source()

    huey_a = SqliteHuey('plan7', immediate=True,
                        immediate_use_memory=False, filename=huey_db)
    inbox_a = Plan7Inbox(huey=huey_a, state_path=state_db, source=source)
    stage_gap(inbox_a)
    assert inbox_a.current_publication('2026-12') is None
    inbox_a.close()
    huey_a.storage.close()

    # A brand-new inbox (the handing-over process) reopens both stores.
    huey_b = SqliteHuey('plan7', immediate=True,
                        immediate_use_memory=False, filename=huey_db)
    inbox_b = Plan7Inbox(huey=huey_b, state_path=state_db, source=source)

    assert inbox_b.state.get_edition('2026-12').edition_no == 2
    report = inbox_b.resume('2026-12')
    assert report['publication_id'] == 'P7-2026-12-v2'
    assert report['fetched'] == []
    assert source.total_calls == 4

    last = inbox_b.reopen('2026-11', NORTH, SCOPE_ORIGINAL)
    old = inbox_b.reopen('2026-12', NORTH, SCOPE_ORIGINAL)
    assert last['count'] == 9
    assert old['count'] == 0

    publication = inbox_b.current_publication('2026-12')
    scopes = {(slot['region'], slot['scope']): slot['count']
              for slot in publication['payload']['slots']}
    assert scopes == {(SOUTH, SCOPE_STANDARD): 5,
                      (NORTH, SCOPE_EXPANDED): 2}
    inbox_b.close()
    huey_b.storage.close()


def test_cli_demo_and_verify(tmp_path, capsys):
    state_dir = str(tmp_path / 'cli-state')
    rc = plan7_main(['demo', '--state-dir', state_dir])
    assert rc == 0
    out = capsys.readouterr().out
    report = json.loads(out)
    assert report['all_passed'] is True
    assert len(report['checks']) >= 20

    # Against the completed demo state, a wrong expected count exits 2.
    rc = plan7_main([
        'verify', '--state-dir', state_dir, '--month', '2026-12',
        '--region', NORTH, '--scope', SCOPE_EXPANDED,
        '--expected-count', '9'])
    assert rc == 2
    verification = json.loads(capsys.readouterr().out)
    assert verification['ok'] is False
    assert verification['observed_count'] == 2

    # The legal empty old scope verifies cleanly via the CLI.
    rc = plan7_main([
        'verify', '--state-dir', state_dir, '--month', '2026-12',
        '--region', NORTH, '--scope', SCOPE_ORIGINAL,
        '--expected-count', '0'])
    assert rc == 0
    verification = json.loads(capsys.readouterr().out)
    assert verification['ok'] is True
    assert verification['observed_count'] == 0
