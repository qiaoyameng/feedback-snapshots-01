"""Tests for resumable incremental issue collection."""

from __future__ import annotations

import pytest
import responses

import gitlab
from gitlab.issues_sync import IssueCollector, ObservationStatus, SourceWindow
from gitlab.issues_sync.store import IssueRecord, timestamp_key
from tests.unit.issues_sync.standin import IssueStandIn


@pytest.fixture
def gl() -> gitlab.Gitlab:
    return gitlab.Gitlab("http://localhost", private_token="token")


@pytest.fixture
def standin() -> IssueStandIn:
    return IssueStandIn()


@pytest.fixture
def store(tmp_path):
    from gitlab.issues_sync import StateStore

    state = StateStore(tmp_path / "state.sqlite3")
    yield state
    state.close()


@pytest.fixture
def rsps(standin):
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        standin.install(mocked)
        yield mocked


def _collector(gl, store, per_page=2):
    return IssueCollector(gl, store, per_page=per_page)


def _run(collector, projects, window=None):
    return collector.begin_run(projects, window or SourceWindow(updated_after=0))


def test_same_iid_newer_update_wins_within_project(gl, store, standin, rsps):
    collector = _collector(gl, store)
    run = _run(collector, ["1"])
    result = collector.collect(run.run_id)

    assert result.pages[0].page == 1
    assert result.pages[0].next_page == 2
    assert result.pages[1].page == 2
    assert result.pages[2].page == 3
    assert result.open is False

    observations = collector.observations("1", 7)
    assert [(o.updated_at, o.state) for o in observations] == [
        ("10", "opened"),
        ("20", "closed"),
    ]
    assert [o.status for o in observations] == [
        ObservationStatus.SUPERSEDED,
        ObservationStatus.CURRENT,
    ]
    state = store.get_issue("1", 7)
    assert state is not None
    assert state.state == "closed"
    assert state.updated_at == "20"
    assert state.pending is False


def test_equal_timestamp_states_are_pending(gl, store, standin, rsps):
    collector = _collector(gl, store)
    run = _run(collector, ["1"])
    standin.insert_replay_row = True
    collector.collect(run.run_id)

    assert standin.insert_replay_row is True
    observations = collector.observations("1", 7)
    same_time = [o for o in observations if o.updated_at == "20"]
    assert {(o.state, o.page) for o in same_time} == {
        ("closed", 2),
        ("reopened", 2),
    }
    assert all(o.status == ObservationStatus.PENDING for o in same_time)
    assert all(o.page == 2 for o in same_time)

    state = store.get_issue("1", 7)
    assert state is not None
    assert state.pending is True
    assert state.state is None
    assert state.confirmed is False

    pending = collector.pending_issues("1")
    assert [(issue.iid, issue.pending) for issue in pending] == [(7, True)]


def test_projects_are_isolated(gl, store, standin, rsps):
    collector = _collector(gl, store)
    run = _run(collector, ["1", "2"])
    collector.collect(run.run_id)

    a_observations = collector.observations("1", 7)
    b_observations = collector.observations("2", 7)
    assert [o.updated_at for o in a_observations] == ["10", "20"]
    assert b_observations and b_observations[0].updated_at == "40"

    assert store.get_issue("1", 7).state == "closed"
    assert store.get_issue("2", 7).state == "closed"
    assert store.get_issue("1", 7).updated_at == "20"
    assert store.get_issue("2", 7).updated_at == "40"


def test_commit_without_confirmation_is_resumed(gl, store, standin, rsps):
    collector = _collector(gl, store)
    run = _run(collector, ["1"])
    run_record = store.get_run(run.run_id)

    # Read page 1 fully, then read page 2 but stop after its commit. This is
    # the "DB committed, page not confirmed, process exited" boundary.
    page1 = collector.fetch_page(run_record, "1", 1)
    collector.commit_page(run_record, "1", page1)
    assert collector.confirm_page(run.run_id, "1", 1) is True

    page2 = collector.fetch_page(run_record, "1", 2)
    collector.commit_page(run_record, "1", page2)

    page2_record = store.get_page(run.run_id, "1", 2)
    assert page2_record is not None
    assert page2_record.status == "committed"
    assert page2_record.next_page == 3
    assert page2_record.next_url is not None
    assert store.last_confirmed_page(run.run_id, "1") == 1

    standin.insert_replay_row = True
    result = collector.resume(run.run_id)

    # Page 2 is re-read with the extra equal-timestamp row and confirmed
    # exactly once, then page 3 is read.
    assert [page.page for page in result.pages] == [2, 3]
    assert result.pages[0].already_committed is True
    assert result.pages[0].confirmed is True
    page2_after = store.get_page(run.run_id, "1", 2)
    assert page2_after.status == "confirmed"
    assert page2_after.next_page == 3

    # No duplicate list rows despite the replay.
    observations = collector.observations("1", 7)
    assert [(o.updated_at, o.state, o.page) for o in observations] == [
        ("10", "opened", 1),
        ("20", "closed", 2),
        ("20", "reopened", 2),
    ]


def test_single_issue_lookup_confirms_one_equal_timestamp_state(
    gl, store, standin, rsps
):
    collector = _collector(gl, store)
    run = _run(collector, ["1"])

    # Seed page 1, then read page 2 and stop between commit and confirmation.
    page1 = collector.fetch_page(store.get_run(run.run_id), "1", 1)
    collector.commit_page(store.get_run(run.run_id), "1", page1)
    collector.confirm_page(run.run_id, "1", 1)

    page2 = collector.fetch_page(store.get_run(run.run_id), "1", 2)
    collector.commit_page(store.get_run(run.run_id), "1", page2)

    # On resume, the re-read page 2 also carries a reopened row at time 20.
    standin.insert_replay_row = True
    replay = collector.fetch_page(store.get_run(run.run_id), "1", 2)
    collector.commit_page(store.get_run(run.run_id), "1", replay)

    state = store.get_issue("1", 7)
    assert state is not None
    assert state.state is None
    assert state.updated_at == "20"
    assert state.pending is True
    assert state.confirmed is False

    confirmed = collector.confirm_issue(run.run_id, "1", 7, state="closed")
    assert confirmed.state == "closed"
    assert confirmed.updated_at == "20"
    assert confirmed.pending is False
    assert confirmed.confirmed is True
    assert standin.get_requests == [("1", 7)]

    # The lookup must have confirmed only the closed observation.
    observations = {(o.state, o.updated_at): o for o in collector.observations("1", 7)}
    assert observations[("closed", "20")].status == ObservationStatus.CONFIRMED
    assert observations[("reopened", "20")].status == ObservationStatus.SUPERSEDED

    # Continue after the confirmation: page 2 is replayed, page 3 follows.
    result = collector.resume(run.run_id)
    assert [page.page for page in result.pages] == [2, 3]
    assert store.get_page(run.run_id, "1", 2).status == "confirmed"
    assert store.get_page(run.run_id, "1", 3).status == "confirmed"

    # Replaying page 2 must not regress to reopened or make the issue pending.
    after = store.get_issue("1", 7)
    assert after.state == "closed"
    assert after.updated_at == "20"
    assert after.pending is False

    observations = collector.observations("1", 7)
    assert [(o.updated_at, o.state, o.page) for o in observations] == [
        ("10", "opened", 1),
        ("20", "closed", 2),
        ("20", "reopened", 2),
    ]
    assert sum(1 for o in observations if o.state == "closed") == 1


def test_replay_after_lookup_does_not_regress_to_equal_timestamp_state(
    gl, store, standin, rsps
):
    """Exact incident order: page 2 committed, replay row appears, then lookup."""

    collector = _collector(gl, store)
    run = _run(collector, ["1"])
    run_id = run.run_id
    run_record = store.get_run(run_id)

    page1 = collector.fetch_page(run_record, "1", 1)
    collector.commit_page(run_record, "1", page1)
    collector.confirm_page(run_id, "1", 1)

    # Page 2 is committed without the reopened row, then we stop before
    # confirming the page.
    page2 = collector.fetch_page(run_record, "1", 2)
    collector.commit_page(run_record, "1", page2)
    assert store.get_page(run_id, "1", 2).status == "committed"

    # Resume: page 2 is re-read and now contains reopened at the same time.
    standin.insert_replay_row = True
    replay = collector.fetch_page(run_record, "1", 2)
    replayed = collector.commit_page(run_record, "1", replay)

    state = store.get_issue("1", 7)
    assert state is not None
    assert state.pending is True
    assert state.state is None
    assert state.updated_at == "20"

    # While pending, a lookup can confirm exactly one of the two states.
    confirmed = collector.confirm_issue(run_id, "1", 7, state="closed")
    assert (confirmed.state, confirmed.updated_at, confirmed.pending) == (
        "closed",
        "20",
        False,
    )
    assert collector.confirm_page(run_id, "1", 2) is True
    assert collector.confirm_page(run_id, "1", 2) is False
    assert replayed.already_committed is True

    # A later replay of page 2 must not roll back the lookup result.
    replay_again = collector.fetch_page(run_record, "1", 2)
    collector.commit_page(run_record, "1", replay_again)
    collector.confirm_page(run_id, "1", 2)

    final = store.get_issue("1", 7)
    assert final.state == "closed"
    assert final.updated_at == "20"
    assert final.pending is False
    assert final.confirmed is True

    observations = {(o.state, o.updated_at): o for o in collector.observations("1", 7)}
    assert observations[("closed", "20")].page == 2
    assert observations[("reopened", "20")].page == 2
    assert observations[("closed", "20")].status == ObservationStatus.CONFIRMED
    assert observations[("reopened", "20")].status == ObservationStatus.SUPERSEDED

    result = collector.resume(run_id)
    assert [page.page for page in result.pages] == [3]


def test_replay_does_not_regress_or_double_confirm(gl, store, standin, rsps):
    collector = _collector(gl, store)
    run = _run(collector, ["1"])
    run_id = run.run_id

    page1 = collector.fetch_page(store.get_run(run_id), "1", 1)
    collector.commit_page(store.get_run(run_id), "1", page1)
    collector.confirm_page(run_id, "1", 1)
    page2 = collector.fetch_page(store.get_run(run_id), "1", 2)
    collector.commit_page(store.get_run(run_id), "1", page2)
    collector.confirm_page(run_id, "1", 2)
    page3 = collector.fetch_page(store.get_run(run_id), "1", 3)
    collector.commit_page(store.get_run(run_id), "1", page3)

    collector.confirm_issue(run_id, "1", 7, state="closed")

    # Replay page 2 after it was already confirmed; confirmation is a no-op.
    replay = collector.fetch_page(store.get_run(run_id), "1", 2)
    replay_result = collector.commit_page(store.get_run(run_id), "1", replay)
    assert replay_result.already_committed is False  # already confirmed
    confirmed_again = collector.confirm_page(run_id, "1", 2)
    assert confirmed_again is False

    page2_record = store.get_page(run_id, "1", 2)
    assert page2_record.confirmed_count == 1
    state = store.get_issue("1", 7)
    assert state.state == "closed"
    assert state.updated_at == "20"
    assert state.pending is False

    result = collector.resume(run_id)
    assert [page.page for page in result.pages] == [3]
    assert result.pages[0].confirmed is True
    assert result.open is False


def test_next_increment_uses_saved_source_window(gl, store, standin, rsps):
    collector = _collector(gl, store)
    first = _run(collector, ["1"], SourceWindow(updated_after=10, updated_before=30))
    collector.collect(first.run_id)
    assert collector.last_source_window() == SourceWindow(
        updated_after=10, updated_before=30
    )

    second = collector.begin_run(["1"])

    assert second.window == SourceWindow(updated_after=10, updated_before=30)
    collector.collect(second.run_id)

    # The same saved window was sent on the second run's page requests.
    assert standin.requested_pages[-3:] == [("1", 1), ("1", 2), ("1", 3)]
    window = collector.last_source_window()
    assert window is not None
    assert window.updated_after == 10
    assert window.updated_before == 30


def test_page_commit_is_single_transaction(gl, store, standin, rsps):
    collector = _collector(gl, store)
    run = _run(collector, ["1"])

    store.commit_page(
        run.run_id,
        "1",
        1,
        [
            IssueRecord(iid=7, state="opened", updated_at=10),
            IssueRecord(iid=7, state="closed", updated_at=10),
        ],
        next_page=2,
    )
    state = store.get_issue("1", 7)
    assert state.pending is True

    # Re-committing the same page is idempotent.
    again = store.commit_page(
        run.run_id,
        "1",
        1,
        [
            IssueRecord(iid=7, state="opened", updated_at=10),
            IssueRecord(iid=7, state="closed", updated_at=10),
        ],
        next_page=2,
    )
    assert again.added_observations == 0
    assert len(store.observations_for("1", 7)) == 2


def test_pending_a_does_not_block_b_ingestion(gl, store, standin, rsps):
    """A stays pending at time 20 while B's #7 is independently recorded."""

    collector = _collector(gl, store)
    run = _run(collector, ["1", "2"], SourceWindow(updated_after=0))
    run_id = run.run_id
    run_record = store.get_run(run_id)

    page_a1 = collector.fetch_page(run_record, "1", 1)
    collector.commit_page(run_record, "1", page_a1)
    collector.confirm_page(run_id, "1", 1)
    page_a2 = collector.fetch_page(run_record, "1", 2)
    collector.commit_page(run_record, "1", page_a2)

    standin.insert_replay_row = True
    replay = collector.fetch_page(run_record, "1", 2)
    collector.commit_page(run_record, "1", replay)
    collector.confirm_page(run_id, "1", 2)

    result = collector.collect(run_id)
    assert [page.project_id for page in result.pages] == ["1", "2"]

    a = store.get_issue("1", 7)
    b = store.get_issue("2", 7)
    assert a.pending is True and a.state is None
    assert b.pending is False and b.state == "closed"
    assert b.updated_at == "40"
    assert b.confirmed is False

    pending = collector.pending_issues()
    assert [(state.project_id, state.iid) for state in pending] == [("1", 7)]

    b_observations = collector.observations("2", 7)
    assert len(b_observations) == 1
    assert b_observations[0].page == 1


def test_only_later_timestamp_replaces_confirmed_state(gl, store, standin, rsps):
    collector = _collector(gl, store)
    run = _run(collector, ["1"])
    run_id = run.run_id

    # Seed page 2 first (time 20), then confirm closed via a single lookup.
    store.commit_page(
        run_id,
        "1",
        2,
        [IssueRecord(iid=7, state="closed", updated_at=20)],
        next_page=3,
    )
    collector.confirm_page(run_id, "1", 2)
    collector.confirm_issue(run_id, "1", 7, state="closed")

    # A later replay at the same timestamp cannot replace the confirmation.
    store.commit_page(
        run_id,
        "1",
        2,
        [
            IssueRecord(iid=7, state="closed", updated_at=20),
            IssueRecord(iid=7, state="reopened", updated_at=20),
        ],
        next_page=3,
    )
    state = store.get_issue("1", 7)
    assert state.state == "closed"
    assert state.pending is False
    assert state.confirmed is True

    # Nor can an older timestamp.
    store.commit_page(
        run_id,
        "1",
        1,
        [IssueRecord(iid=7, state="opened", updated_at=10)],
        next_page=2,
    )
    state = store.get_issue("1", 7)
    assert state.state == "closed"

    # A later timestamp does replace the confirmed state.
    store.commit_page(
        run_id,
        "1",
        3,
        [IssueRecord(iid=7, state="opened", updated_at=30)],
        next_page=None,
    )
    state = store.get_issue("1", 7)
    assert state.state == "opened"
    assert state.updated_at == 30
    assert state.pending is False


def test_confirmed_last_page_completes_on_resume(gl, store, standin, rsps):
    collector = _collector(gl, store)
    run = _run(collector, ["2"])
    run_id = run.run_id
    run_record = store.get_run(run_id)

    fetched = collector.fetch_page(run_record, "2", 1)
    collector.commit_page(run_record, "2", fetched)
    assert collector.confirm_page(run_id, "2", 1) is True

    # Process exited before the project was marked done.
    assert store.project_run_status(run_id, "2") == "pending"
    result = collector.resume(run_id)
    assert result.pages == ()
    assert result.open is False
    assert store.project_run_status(run_id, "2") == "done"


def test_resume_skips_to_page_after_confirmed(gl, store, standin, rsps):
    collector = _collector(gl, store)
    run = _run(collector, ["1"])
    run_id = run.run_id
    run_record = store.get_run(run_id)

    page1 = collector.fetch_page(run_record, "1", 1)
    collector.commit_page(run_record, "1", page1)
    collector.confirm_page(run_id, "1", 1)
    page2 = collector.fetch_page(run_record, "1", 2, next_url=page1.next_url)
    collector.commit_page(run_record, "1", page2)
    # Simulate exit before confirming page 2.
    result = collector.resume(run_id)
    assert [page.page for page in result.pages] == [2, 3]
    assert result.pages[0].already_committed is True


def test_timestamp_key_normalizes_int_float_and_iso():
    values = [10, "10", 10.0]
    assert {timestamp_key(v) for v in values} == {timestamp_key(10)}

    earlier = timestamp_key("2026-12-08T00:00:00Z")
    later = timestamp_key("2026-12-08T00:00:01Z")
    assert earlier < later
