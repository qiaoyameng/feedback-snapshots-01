"""Regression tests for the issue daily-report incremental merge.

These tests exercise the real python-gitlab objects produced by the global
``gl.issues`` manager and by project-scoped ``project.issues`` managers. They
pin down:

* the raw server response vs. attribute access vs. both ``asdict`` modes;
* absent labels (no label update) vs. an explicit empty list (clear labels);
* quarantining an explicit server ``project_id`` that conflicts with the
  owning manager, without letting manager-filled context mask the conflict;
* order-independent merging and faithful replay after withdrawing a response.
"""

from __future__ import annotations

import gitlab
import pytest

from gitlab.v4.objects.issues import Issue, ProjectIssue
from gitlab.v4.report import LABELS, IssueDailyReport, Observation

T1 = "2026-12-08T10:00:00Z"
T2 = "2026-12-08T12:00:00Z"
IID = 7


@pytest.fixture
def gl():
    return gitlab.Gitlab(
        "http://localhost", private_token="private_token", api_version="4"
    )


@pytest.fixture
def global_manager(gl):
    return gl.issues


@pytest.fixture
def project_a_manager(gl):
    return gl.projects.get(1, lazy=True).issues


@pytest.fixture
def project_b_manager(gl):
    return gl.projects.get(2, lazy=True).issues


def make_full_urgent(project_a_manager) -> ProjectIssue:
    """Project A issue with a full, explicit label observation: [urgent]."""
    return ProjectIssue(
        project_a_manager,
        {
            "id": 100,
            "iid": IID,
            "project_id": 1,
            "labels": ["urgent"],
            "updated_at": T1,
        },
    )


def make_local_no_labels(project_a_manager) -> ProjectIssue:
    """Same-timestamp local record: no project id and no labels in payload."""
    return ProjectIssue(
        project_a_manager,
        {"id": 100, "iid": IID, "updated_at": T1},
    )


def make_global_empty_labels(global_manager) -> Issue:
    """Global response explicitly attributing project 1 and clearing labels."""
    return Issue(
        global_manager,
        {
            "id": 100,
            "iid": IID,
            "project_id": 1,
            "labels": [],
            "updated_at": T1,
        },
    )


def make_cross_project_conflict(project_a_manager) -> ProjectIssue:
    """Later same-IID response fetched via project A but claiming project 2."""
    return ProjectIssue(
        project_a_manager,
        {"id": 101, "iid": IID, "project_id": 2, "updated_at": T2},
    )


# --------------------------------------------------------------------------- #
# Raw response, attribute access and the two asdict modes
# --------------------------------------------------------------------------- #


def test_local_record_keeps_raw_payload_and_manager_context_apart(
    project_a_manager,
):
    obj = make_local_no_labels(project_a_manager)
    observation = Observation.from_object(obj)

    # Raw response: only what the server sent; no project id and no labels.
    assert observation.raw == {"id": 100, "iid": IID, "updated_at": T1}
    assert observation.asdict_plain == observation.raw
    assert "project_id" not in observation.raw
    assert LABELS not in observation.raw
    assert observation.explicit == frozenset({"id", "iid", "updated_at"})

    # Attribute access still resolves the project id from the manager context.
    # python-gitlab stores parent attrs as strings; the engine normalizes them.
    assert obj.project_id == "1"
    assert project_a_manager.parent_attrs == {"project_id": "1"}
    assert observation.manager_project_id == 1
    assert observation.explicit_project_id is None

    # But labels are genuinely absent: attribute access fails and the field is
    # reported as "no label update", not as an empty list.
    with pytest.raises(AttributeError):
        obj.labels
    assert observation.labels is None
    assert observation.has_label_update is False

    # The parent-merged asdict fills in project id from the manager but never
    # invents a labels entry.
    merged = obj.asdict(with_parent_attrs=True)
    assert merged["project_id"] == "1"
    assert LABELS not in merged
    assert observation.asdict_with_parent == merged
    assert observation.source_kind == "project"


def test_global_empty_labels_is_explicit_clear(global_manager):
    obj = make_global_empty_labels(global_manager)
    observation = Observation.from_object(obj)

    # The server explicitly provided both attribution and an empty label list.
    assert observation.raw["project_id"] == 1
    assert observation.raw[LABELS] == []
    assert observation.labels == []
    assert observation.has_label_update is True
    assert observation.explicit_project_id == 1

    # A global manager carries no project context of its own.
    assert observation.manager_project_id is None
    assert global_manager.parent_attrs == {}
    assert observation.source_kind == "global"

    # Both asdict modes agree because there is no parent context to merge.
    assert observation.asdict_plain == observation.asdict_with_parent
    assert obj.attributes[LABELS] == []


def test_full_urgent_observation(project_a_manager):
    obj = make_full_urgent(project_a_manager)
    observation = Observation.from_object(obj)

    assert observation.labels == ["urgent"]
    assert observation.has_label_update is True
    assert observation.explicit_project_id == 1
    assert observation.manager_project_id == 1
    assert observation.has_conflict is False
    assert observation.key == (1, IID)


# --------------------------------------------------------------------------- #
# Main scenario, rotated arrival order for the local and global records
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("global_first", [False, True])
def test_merge_ends_with_explicit_empty_labels_regardless_of_order(
    project_a_manager, global_manager, global_first
):
    urgent = make_full_urgent(project_a_manager)
    local = make_local_no_labels(project_a_manager)
    empty = make_global_empty_labels(global_manager)

    middle = [empty, local] if global_first else [local, empty]
    report = IssueDailyReport()
    for obj in [urgent, *middle]:
        report.add(obj)

    row = report.row((1, IID))

    # The explicit empty list wins and is distinguishable from "no update".
    assert row.labels == []
    assert row.updated_at == T1
    assert row.changed_fields == [LABELS]

    # Only records that actually carried labels produce a label change; the
    # local record that omitted labels never does.
    flag_by_source = [
        (o.source_manager, o.has_label_update) for o in report.observations
    ]
    if global_first:
        expected_flags = [
            ("ProjectIssueManager", True),  # urgent
            ("IssueManager", True),  # global empty labels
            ("ProjectIssueManager", False),  # local, no labels
        ]
    else:
        expected_flags = [
            ("ProjectIssueManager", True),  # urgent
            ("ProjectIssueManager", False),  # local, no labels
            ("IssueManager", True),  # global empty labels
        ]
    assert flag_by_source == expected_flags

    # All three confirmed observations feed the row's provenance.
    assert row.sources[0] == "ProjectIssueManager"
    assert set(row.sources) == {"ProjectIssueManager", "IssueManager"}
    assert len(row.sources) == 3


def test_local_record_alone_does_not_create_label_change(project_a_manager):
    report = IssueDailyReport()
    report.add(make_local_no_labels(project_a_manager))

    row = report.row((1, IID))
    assert row.labels is None
    assert row.changed_fields == []


def test_stale_explicit_labels_cannot_roll_back_newer_state(project_a_manager):
    # A newer observation arrives first; an older explicit-label record that
    # shows up late must not roll the confirmed labels backwards.
    newer = ProjectIssue(
        project_a_manager,
        {
            "id": 100,
            "iid": IID,
            "project_id": 1,
            "labels": ["urgent"],
            "updated_at": T2,
        },
    )
    stale = ProjectIssue(
        project_a_manager,
        {
            "id": 100,
            "iid": IID,
            "project_id": 1,
            "labels": ["stale"],
            "updated_at": T1,
        },
    )

    report = IssueDailyReport().replay([newer, stale])

    row = report.row((1, IID))
    assert row.labels == ["urgent"]
    assert row.updated_at == T2
    assert row.changed_fields == [LABELS]


# --------------------------------------------------------------------------- #
# Cross-project conflict: quarantine and the asdict masking trap
# --------------------------------------------------------------------------- #


def test_cross_project_conflict_is_quarantined_and_masked(
    project_a_manager, project_b_manager, global_manager
):
    conflict = make_cross_project_conflict(project_a_manager)
    observation = Observation.from_object(conflict)

    # Raw payload and manager context disagree, which the engine must detect.
    assert observation.explicit_project_id == 2
    assert observation.manager_project_id == 1
    assert observation.has_conflict is True

    # A genuine project-2 object renders identically once parent attrs are
    # merged: the conflict is invisible if only `.attributes` is consulted.
    genuine = ProjectIssue(
        project_b_manager,
        {"id": 101, "iid": IID, "project_id": 2, "updated_at": T2},
    )
    assert conflict.asdict(with_parent_attrs=True) == genuine.attributes
    assert Observation.from_object(genuine).has_conflict is False

    report = IssueDailyReport()
    report.add(make_full_urgent(project_a_manager))
    report.add(make_local_no_labels(project_a_manager))
    report.add(make_global_empty_labels(global_manager))
    confirmed_sources_before_conflict = len(report.row((1, IID)).sources)
    report.add(conflict)

    # The conflict is isolated and never creates a project-2 confirmed row.
    assert len(report.quarantine) == 1
    quarantined = report.quarantine[0]
    assert quarantined.expected_project_id == 1
    assert quarantined.explicit_project_id == 2
    assert quarantined.observation.key == (2, IID)
    assert all(row.key != (2, IID) for row in report.rows)

    # The confirmed project-1 row is untouched by the quarantined observation:
    # its provenance and empty labels are exactly as they were before.
    row = report.row((1, IID))
    assert row.labels == []
    assert len(row.sources) == confirmed_sources_before_conflict
    assert quarantined.observation.source_manager == "ProjectIssueManager"


# --------------------------------------------------------------------------- #
# Withdraw the explicit empty-label response and faithfully replay
# --------------------------------------------------------------------------- #


def test_withdrawing_empty_label_response_restores_urgent(
    project_a_manager, global_manager
):
    urgent = make_full_urgent(project_a_manager)
    local = make_local_no_labels(project_a_manager)
    empty = make_global_empty_labels(global_manager)
    conflict = make_cross_project_conflict(project_a_manager)

    # First run: everything present, labels end explicitly empty.
    first = IssueDailyReport()
    for obj in [urgent, local, empty, conflict]:
        first.add(obj)
    assert first.row((1, IID)).labels == []
    assert len(first.quarantine) == 1

    # Withdraw the global empty-label response, then replay from scratch.
    replayed = IssueDailyReport().replay([urgent, local, conflict])

    row = replayed.row((1, IID))
    # urgent is restored: neither manager context (local) nor the quarantined
    # conflict record is allowed to clear the labels.
    assert row.labels == ["urgent"]
    assert row.changed_fields == [LABELS]

    # The conflict stays isolated through replay and still cannot clear labels.
    assert len(replayed.quarantine) == 1
    assert all(r.key != (2, IID) for r in replayed.rows)


def test_replay_without_conflict_or_empty_keeps_urgent(project_a_manager):
    urgent = make_full_urgent(project_a_manager)
    local = make_local_no_labels(project_a_manager)

    report = IssueDailyReport().replay([urgent, local])

    row = report.row((1, IID))
    assert row.labels == ["urgent"]
    assert row.changed_fields == [LABELS]
    assert report.quarantine == []
