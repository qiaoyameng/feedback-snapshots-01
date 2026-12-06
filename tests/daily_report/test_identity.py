from __future__ import annotations

import pytest

from daily_report.identity import BRANCH, TAG, RefKey, parse_ref_spec


def test_same_name_branch_and_tag_are_distinct_keys() -> None:
    branch = RefKey("42", BRANCH, "release", project_id="42")
    tag = RefKey("42", TAG, "release", project_id="42")

    assert branch != tag
    assert hash(branch) != hash(tag)
    assert branch.storage_key == ("42", "branch", "release")
    assert tag.storage_key == ("42", "tag", "release")
    assert branch.source_label == "branch:release"
    assert tag.source_label == "tag:release"


def test_full_name_with_slash_is_preserved() -> None:
    key = parse_ref_spec("branch:feature/login-2026")
    assert key.kind == BRANCH
    assert key.name == "feature/login-2026"
    assert key.row_id.endswith("branch/feature/login-2026")

    tag = parse_ref_spec("tag:release/v1.2.3")
    assert tag.name == "release/v1.2.3"


def test_parse_ref_spec_requires_category() -> None:
    with pytest.raises(ValueError):
        parse_ref_spec("release")
    with pytest.raises(ValueError):
        parse_ref_spec("mr:123")


def test_ref_key_rejects_empty_name_and_bad_kind() -> None:
    with pytest.raises(ValueError):
        RefKey("42", BRANCH, "")
    with pytest.raises(ValueError):
        RefKey("42", "merge_request", "x")  # type: ignore[arg-type]
