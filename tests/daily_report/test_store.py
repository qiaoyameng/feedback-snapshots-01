from __future__ import annotations

from pathlib import Path

import pytest

from daily_report.identity import BRANCH, TAG, RefKey
from daily_report.store import ReportStore


@pytest.fixture
def store(tmp_path: Path) -> ReportStore:
    db = ReportStore(tmp_path / "report.db")
    db.create_round("round-1")
    yield db
    db.close()


def _commit(sha: str, title: str | None = None) -> dict:
    return {
        "sha": sha,
        "short_id": sha[:8],
        "title": title or f"commit {sha[:8]}",
        "author_name": "A",
        "author_email": "a@example.test",
        "authored_date": "2026-12-01T00:00:00Z",
        "committed_date": "2026-12-01T00:00:00Z",
        "message": title or sha,
        "parent_ids": [],
    }


def test_page_batch_redelivery_is_idempotent(store: ReportStore) -> None:
    key = RefKey("42", BRANCH, "release")
    payload = [_commit("a" * 40), _commit("b" * 40)]

    first = store.save_page_batch("round-1", key, "a" * 40, 1, payload)
    assert first.duplicated is False
    assert first.commit_shas == ["a" * 40, "b" * 40]

    # Simulate the previous page being delivered again (at-least-once replay
    # or restart after the page write but before the cursor checkpoint).
    again = store.save_page_batch("round-1", key, "a" * 40, 1, payload)
    assert again.duplicated is True
    assert again.obs_id == first.obs_id
    assert again.seq == first.seq

    assert store.count_commits("42") == 2
    assert store.conn.execute("SELECT COUNT(*) FROM page_batches").fetchone()[0] == 1
    assert store.conn.execute(
        "SELECT COUNT(*) FROM observations WHERE obs_type='commits_page'"
    ).fetchone()[0] == 1
    assert store.conn.execute("SELECT COUNT(*) FROM commit_provenance").fetchone()[0] == 2
    assert store.conn.execute(
        "SELECT COUNT(*) FROM (SELECT DISTINCT project_key, sha, obs_id FROM commit_provenance)"
    ).fetchone()[0] == 2


def test_same_commit_from_branch_and_tag_has_two_provenance_links(
    store: ReportStore,
) -> None:
    branch = RefKey("42", BRANCH, "release")
    tag = RefKey("42", TAG, "release")
    shared = "c" * 40

    store.save_page_batch(
        "round-1", branch, "a" * 40, 2, [_commit(shared)]
    )
    store.save_page_batch(
        "round-1", tag, "d" * 40, 2, [_commit(shared)]
    )

    # Commit catalog has exactly one row per project + full SHA.
    assert store.count_commits("42") == 1
    attrs = store.attribution_tuples("round-1")
    assert attrs == {
        (shared, BRANCH, "release", 2),
        (shared, TAG, "release", 2),
    }


def test_commit_upsert_keeps_single_row_across_rounds(store: ReportStore) -> None:
    key = RefKey("42", BRANCH, "release")
    store.save_page_batch("round-1", key, "a" * 40, 1, [_commit("a" * 40)])
    store.create_round("round-2")
    store.save_page_batch("round-2", key, "a" * 40, 1, [_commit("a" * 40, "richer title")])

    assert store.count_commits("42") == 1
    assert store.commit_row_count_for_round("round-1") == 1
    assert store.commit_row_count_for_round("round-2") == 1
    # Provenance accumulates per round/observation.
    assert store.conn.execute(
        "SELECT COUNT(*) FROM commit_provenance"
    ).fetchone()[0] == 2


def test_round_resume_reuses_open_round_and_scan(store: ReportStore) -> None:
    rid = store.create_round("same-id")
    assert rid == "same-id"
    scan = store.ensure_scan(rid, RefKey("42", BRANCH, "release"), 1)
    assert scan["status"] == "pending"
    store.set_scan_start(rid, RefKey("42", BRANCH, "release"),
                         start_head="a" * 40, obs_seq=1)
    store.advance_cursor(rid, RefKey("42", BRANCH, "release"), 1, "b" * 40, 2)

    reopened = ReportStore(store.path)
    try:
        scan2 = reopened.get_scan(rid, RefKey("42", BRANCH, "release"))
        assert scan2 is not None
        assert scan2["start_head"] == "a" * 40
        assert scan2["last_success_page"] == 1
        assert reopened.get_open_round()["round_id"] == rid
    finally:
        reopened.close()
