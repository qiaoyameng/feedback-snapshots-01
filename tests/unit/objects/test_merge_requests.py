"""
GitLab API:
https://docs.gitlab.com/ce/api/merge_requests.html
https://docs.gitlab.com/ee/api/deployments.html#list-of-merge-requests-associated-with-a-deployment
"""

import re

import pytest
import responses

from gitlab.base import RESTObjectList
from gitlab.v4.objects import (
    ProjectDeploymentMergeRequest,
    ProjectIssue,
    ProjectMergeRequest,
    ProjectMergeRequestReviewerDetail,
)

mr_content = {
    "id": 1,
    "iid": 1,
    "project_id": 3,
    "title": "test1",
    "description": "fixed login page css paddings",
    "state": "merged",
    "merged_by": {
        "id": 87854,
        "name": "Douwe Maan",
        "username": "DouweM",
        "state": "active",
        "avatar_url": "https://gitlab.example.com/uploads/-/system/user/avatar/87854/avatar.png",
        "web_url": "https://gitlab.com/DouweM",
    },
    "reviewers": [
        {
            "id": 2,
            "name": "Sam Bauch",
            "username": "kenyatta_oconnell",
            "state": "active",
            "avatar_url": "https://www.gravatar.com/avatar/956c92487c6f6f7616b536927e22c9a0?s=80&d=identicon",
            "web_url": "http://gitlab.example.com//kenyatta_oconnell",
        }
    ],
}

reviewers_content = [
    {
        "user": {
            "id": 2,
            "name": "Sam Bauch",
            "username": "kenyatta_oconnell",
            "state": "active",
            "avatar_url": "https://www.gravatar.com/avatar/956c92487c6f6f7616b536927e22c9a0?s=80&d=identicon",
            "web_url": "http://gitlab.example.com//kenyatta_oconnell",
        },
        "state": "unreviewed",
        "created_at": "2022-07-27T17:03:27.684Z",
    }
]

related_issues = [
    {
        "id": 1,
        "iid": 1,
        "project_id": 1,
        "title": "Fake Title for Merge Requests via API",
        "description": "Something here",
        "state": "closed",
        "created_at": "2024-05-14T04:01:40.042Z",
        "updated_at": "2024-06-13T05:29:13.661Z",
        "closed_at": "2024-06-13T05:29:13.602Z",
        "closed_by": {
            "id": 2,
            "name": "Sam Bauch",
            "username": "kenyatta_oconnell",
            "state": "active",
            "avatar_url": "https://www.gravatar.com/avatar/956c92487c6f6f7616b536927e22c9a0?s=80&d=identicon",
            "web_url": "http://gitlab.example.com/kenyatta_oconnell",
        },
        "labels": ["FakeCategory", "fake:ml"],
        "assignees": [
            {
                "id": 2,
                "name": "Sam Bauch",
                "username": "kenyatta_oconnell",
                "state": "active",
                "avatar_url": "https://www.gravatar.com/avatar/956c92487c6f6f7616b536927e22c9a0?s=80&d=identicon",
                "web_url": "http://gitlab.example.com/kenyatta_oconnell",
            }
        ],
        "author": {
            "id": 2,
            "name": "Sam Bauch",
            "username": "kenyatta_oconnell",
            "state": "active",
            "avatar_url": "https://www.gravatar.com/avatar/956c92487c6f6f7616b536927e22c9a0?s=80&d=identicon",
            "web_url": "http://gitlab.example.com//kenyatta_oconnell",
        },
        "type": "ISSUE",
        "assignee": {
            "id": 4459593,
            "username": "fakeuser",
            "name": "Fake User",
            "state": "active",
            "locked": False,
            "avatar_url": "https://example.com/uploads/-/system/user/avatar/4459593/avatar.png",
            "web_url": "https://example.com/fakeuser",
        },
        "user_notes_count": 9,
        "merge_requests_count": 0,
        "upvotes": 1,
        "downvotes": 0,
        "due_date": None,
        "confidential": False,
        "discussion_locked": None,
        "issue_type": "issue",
        "web_url": "https://example.com/fakeorg/fakeproject/-/issues/461536",
        "time_stats": {
            "time_estimate": 0,
            "total_time_spent": 0,
            "human_time_estimate": None,
            "human_total_time_spent": None,
        },
        "task_completion_status": {"count": 0, "completed_count": 0},
        "weight": None,
        "blocking_issues_count": 0,
    }
]


@pytest.fixture
def resp_list_merge_requests():
    with responses.RequestsMock() as rsps:
        rsps.add(
            method=responses.GET,
            url=re.compile(
                r"http://localhost/api/v4/projects/1/(deployments/1/)?merge_requests"
            ),
            json=[mr_content],
            content_type="application/json",
            status=200,
        )
        yield rsps


@pytest.fixture
def resp_get_merge_request_reviewers():
    with responses.RequestsMock() as rsps:
        rsps.add(
            method=responses.GET,
            url="http://localhost/api/v4/projects/1/merge_requests/1",
            json=mr_content,
            content_type="application/json",
            status=200,
        )
        rsps.add(
            method=responses.GET,
            url="http://localhost/api/v4/projects/3/merge_requests/1/reviewers",
            json=reviewers_content,
            content_type="application/json",
            status=200,
        )
        yield rsps


@pytest.fixture
def resp_list_merge_requests_related_issues():
    with responses.RequestsMock() as rsps:
        rsps.add(
            method=responses.GET,
            url="http://localhost/api/v4/projects/1/merge_requests/1",
            json=mr_content,
            content_type="application/json",
            status=200,
        )
        rsps.add(
            method=responses.GET,
            url="http://localhost/api/v4/projects/1/merge_requests/1/related_issues",
            json=related_issues,
            content_type="application/json",
            status=200,
        )
        yield rsps


def test_list_project_merge_requests(project, resp_list_merge_requests):
    mrs = project.mergerequests.list()
    assert isinstance(mrs[0], ProjectMergeRequest)
    assert mrs[0].iid == mr_content["iid"]


def test_list_deployment_merge_requests(project, resp_list_merge_requests):
    deployment = project.deployments.get(1, lazy=True)
    mrs = deployment.mergerequests.list()
    assert isinstance(mrs[0], ProjectDeploymentMergeRequest)
    assert mrs[0].iid == mr_content["iid"]


def test_get_merge_request_reviewers(project, resp_get_merge_request_reviewers):
    mr = project.mergerequests.get(1)
    reviewers_details = mr.reviewer_details.list()
    assert isinstance(mr, ProjectMergeRequest)
    assert isinstance(reviewers_details, list)
    assert isinstance(reviewers_details[0], ProjectMergeRequestReviewerDetail)
    assert mr.reviewers[0]["name"] == reviewers_details[0].user["name"]
    assert reviewers_details[0].state == "unreviewed"
    assert reviewers_details[0].created_at == "2022-07-27T17:03:27.684Z"


def test_list_related_issues(project, resp_list_merge_requests_related_issues):
    mr = project.mergerequests.get(1)
    this_mr_related_issues = mr.related_issues()
    the_issue = next(iter(this_mr_related_issues))
    assert isinstance(mr, ProjectMergeRequest)
    assert isinstance(this_mr_related_issues, RESTObjectList)
    assert isinstance(the_issue, ProjectIssue)
    assert the_issue.title == related_issues[0]["title"]


def _discussion_page(items, page, next_page=None, next_url=None):
    headers = {
        "X-Page": str(page),
        "X-Prev-Page": str(page - 1) if page > 1 else "",
        "X-Next-Page": str(next_page) if next_page else "",
        "X-Per-Page": "1",
        "X-Total-Pages": "2",
        "X-Total": "2",
    }
    if next_url is not None:
        headers["Link"] = f'<{next_url}>; rel="next"'
    return {"json": items, "headers": headers, "status": 200}


def test_discussion_pagination_is_bound_to_its_parent(project, another_project):
    """Same MR IIDs in two projects must never share a discussion page cursor."""
    first_path = "/api/v4/projects/1/merge_requests/7/discussions"
    second_path = "/api/v4/projects/2/merge_requests/7/discussions"

    first_mr = project.mergerequests.get(7, lazy=True)
    second_mr = another_project.mergerequests.get(7, lazy=True)

    with responses.RequestsMock() as rsps:
        rsps.add(
            responses.GET,
            "http://localhost" + first_path,
            **_discussion_page(
                [{"id": "a1", "notes": []}],
                1,
                2,
                "http://localhost" + first_path + "?page=2",
            ),
        )
        rsps.add(
            responses.GET,
            "http://localhost" + first_path,
            **_discussion_page([{"id": "a2", "notes": []}], 2),
            match=[responses.matchers.query_param_matcher({"page": "2"})],
        )
        rsps.add(
            responses.GET,
            "http://localhost" + second_path,
            **_discussion_page(
                [{"id": "b1", "notes": []}],
                1,
                2,
                "http://localhost" + second_path + "?page=2",
            ),
        )
        rsps.add(
            responses.GET,
            "http://localhost" + second_path,
            **_discussion_page([{"id": "b2", "notes": []}], 2),
            match=[responses.matchers.query_param_matcher({"page": "2"})],
        )

        first = first_mr.discussions.list(iterator=True)
        second = second_mr.discussions.list(iterator=True)

        assert first.current_page == 1
        assert second.current_page == 1
        assert first.manager.parent_attrs == {"project_id": "1", "mr_iid": "7"}
        assert second.manager.parent_attrs == {"project_id": "2", "mr_iid": "7"}

        first_page_one = next(first)
        assert first_page_one.id == "a1"

        second_item = next(second)
        assert second_item.id == "b1"

        # Finish the first listing. Its second page must stay on project 1.
        first_page_two = next(first)
        assert first_page_two.id == "a2"

        second_page_two = next(second)
        assert second_page_two.id == "b2"

        seen_paths = [call.request.url for call in rsps.calls]

    assert any(first_path + "?page=2" in url for url in seen_paths)
    assert any(second_path + "?page=2" in url for url in seen_paths)


def test_discussion_pages_survive_parent_refresh(project):
    """A delayed discussion page keeps the parent version it was read from."""
    mr = project.mergerequests.get(7, lazy=True)
    path = "/api/v4/projects/1/merge_requests/7/discussions"

    with responses.RequestsMock() as rsps:
        rsps.add(
            responses.GET,
            "http://localhost" + path,
            **_discussion_page(
                [{"id": "a1", "notes": []}],
                1,
                2,
                "http://localhost" + path + "?page=2",
            ),
        )
        rsps.add(
            responses.GET,
            "http://localhost" + path,
            **_discussion_page([{"id": "a2", "notes": []}], 2),
            match=[responses.matchers.query_param_matcher({"page": "2"})],
        )

        discussions = mr.discussions.list(iterator=True)
        assert next(discussions).id == "a1"

        # The parent is updated (for example, its display name changed or its
        # target branch was retargeted) while the child page is still pending.
        mr._update_attrs(
            {
                "iid": 7,
                "project_id": 1,
                "name": "renamed display",
                "target_branch": "release",
            }
        )

        # The delayed second page still belongs to the captured parent version.
        assert discussions.manager.parent_attrs == {"project_id": "1", "mr_iid": "7"}
        assert discussions.manager.path == "/projects/1/merge_requests/7/discussions"
        assert next(discussions).id == "a2"

        assert rsps.calls[-1].request.url == "http://localhost" + path + "?page=2"
