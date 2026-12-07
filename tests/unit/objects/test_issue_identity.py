"""Identity semantics for project issues and the reconciliation registry."""

import pytest

from gitlab.v4.objects import (
    IssueIdentityRegistry,
    IssueRef,
    ProjectIssue,
)


def _issue(gl, project_id, iid, global_id, title="issue"):
    issue = gl.projects.get(project_id, lazy=True).issues.get(iid, lazy=True)
    issue._update_attrs(
        {
            "id": global_id,
            "iid": iid,
            "project_id": project_id,
            "title": title,
        }
    )
    return issue


def test_project_issue_identity_is_scoped_by_project(gl):
    first = _issue(gl, 1, 3, 100)
    same = _issue(gl, 1, 3, 100)
    other = _issue(gl, 2, 3, 200)

    assert first == same
    assert hash(first) == hash(same)
    assert first != other
    assert len({first, same, other}) == 2
    assert first.get_identity_key() == (1, 3)
    assert other.get_identity_key() == (2, 3)


def test_project_issue_identity_without_project_scope(gl):
    class UnscopedIssue(ProjectIssue):
        _id_scope_attrs = ()

    manager = gl.projects.get(1, lazy=True).issues
    issue = ProjectIssue(manager, {"iid": 3})
    bare = UnscopedIssue(manager, {"iid": 3})

    assert issue.get_identity_key() == ("1", 3)
    assert bare.get_identity_key() == (3,)
    assert bare == UnscopedIssue(manager, {"iid": 3})


def test_registry_separates_same_number_in_different_projects(gl):
    first = _issue(gl, 1, 3, 100)
    other = _issue(gl, 2, 3, 200)
    registry = IssueIdentityRegistry()
    registry.register(first)
    registry.register(other)

    assert registry.global_id_for(IssueRef(1, 3)) == 100
    assert registry.global_id_for(IssueRef(2, 3)) == 200
    assert registry.resolve_number(3, project_id=1) == IssueRef(1, 3)
    assert registry.resolve_number(3, project_id=2) == IssueRef(2, 3)

    checks = registry.stats()
    assert checks["primary_records"] == 2
    assert checks["stable_foreign_keys"] is True
    assert checks["same_number_issues"] == [
        {"iid": 3, "global_ids": [100, 200], "projects": [1, 2]}
    ]


def test_registry_links_migrated_issue_in_both_directions(gl):
    old = _issue(gl, 1, 3, 100)
    new = _issue(gl, 3, 7, 100)
    registry = IssueIdentityRegistry()
    registry.register(old)
    registry.record_migration(old, new)

    assert registry.resolve(IssueRef(1, 3)) == IssueRef(3, 7)
    assert registry.resolve(IssueRef(3, 7)) == IssueRef(3, 7)
    assert registry.migrated_from(new) == IssueRef(1, 3)
    assert registry.canonical_ref(100) == IssueRef(3, 7)
    assert registry.global_id_for(IssueRef(3, 7)) == 100

    identity = registry.global_issues()[0]
    assert identity.global_id == 100
    assert identity.canonical == IssueRef(3, 7)
    assert IssueRef(1, 3) in identity.archived


def test_registry_late_archive_does_not_replace_early_identity(gl):
    old = _issue(gl, 1, 3, 100)
    registry = IssueIdentityRegistry()
    registry.register(old)
    registry.record_migration(old, _issue(gl, 3, 7, 100))

    late = _issue(gl, 1, 3, 300)
    registry.register(late, archived=True)

    assert registry.global_id_for(IssueRef(1, 3)) == 100
    pending = registry.pending()
    assert len(pending) == 1
    assert pending[0].confirmed is False
    assert pending[0].source == IssueRef(1, 3)
    assert registry.stats()["pending_associations"] == 1


def test_registry_link_correction_keeps_real_issue_distinct(gl):
    moved = _issue(gl, 3, 7, 100)
    other = _issue(gl, 2, 3, 200)
    registry = IssueIdentityRegistry()
    registry.register(moved)
    registry.register(other)
    registry.record_link_correction(IssueRef(2, 3), IssueRef(3, 7), global_id=100)

    report = registry.report()
    assert [item["global_id"] for item in report["global"]] == [100, 200]
    assert report["projects"]["2"][0]["global_id"] == 200
    assert report["checks"]["stable_foreign_keys"] is True
    assert report["checks"]["pending_associations"] == 0


def test_registry_resolves_number_with_event_scope(gl):
    first = _issue(gl, 1, 3, 100)
    registry = IssueIdentityRegistry()
    registry.register(first)
    registry.record_migration(first, _issue(gl, 3, 7, 100))

    assert registry.resolve_reference("#3", project_id=1) == IssueRef(3, 7)
    assert registry.resolve_reference("1#3", project_id=1) == IssueRef(3, 7)
    assert registry.resolve_reference("2#3", project_id=1) == IssueRef(2, 3)
    with pytest.raises(ValueError):
        registry.resolve_reference("#3")


def test_registry_report_shape(gl):
    issue = _issue(gl, 1, 3, 100)
    registry = IssueIdentityRegistry()
    registry.register(issue)

    report = registry.report()
    assert report["global"][0]["canonical"] == "1#3"
    assert report["projects"]["1"][0]["global_id"] == 100
    assert report["checks"]["primary_records"] == 1
    assert isinstance(registry.project_issues(1), list)
