"""Adapter around the installed ``python-gitlab`` client.

All collection traffic goes through :class:`gitlab.Gitlab` and its
managers (``projects`` / ``branches`` / ``tags`` / ``commits``); this
module only normalizes the returned objects into plain data so the
collector and store stay independent of REST object details.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import gitlab
from gitlab.exceptions import GitlabGetError

from .identity import BRANCH, TAG, RefKey


class RefNotFound(Exception):
    """The actual reference verification request returned HTTP 404."""

    def __init__(self, key: RefKey, response_code: int | None = 404) -> None:
        self.key = key
        self.response_code = response_code
        super().__init__(f"{key.source_label} not found (HTTP {response_code})")


class SourceRequestError(Exception):
    """A reference/commit request failed with a non-404 transport/HTTP error."""

    def __init__(self, message: str, *, response_code: int | None = None) -> None:
        self.response_code = response_code
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class RefHead:
    name: str
    sha: str


@dataclass(slots=True)
class ProjectHandle:
    project_key: str
    project_id: str
    project_path: str | None
    gl_project: Any = field(repr=False)


@dataclass(frozen=True, slots=True)
class CommitData:
    sha: str
    short_id: str | None
    title: str | None
    author_name: str | None
    author_email: str | None
    authored_date: str | None
    committed_date: str | None
    message: str | None
    parent_ids: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sha": self.sha,
            "short_id": self.short_id,
            "title": self.title,
            "author_name": self.author_name,
            "author_email": self.author_email,
            "authored_date": self.authored_date,
            "committed_date": self.committed_date,
            "message": self.message,
            "parent_ids": list(self.parent_ids),
        }


def _commit_sha(ref_object: Any) -> str:
    commit = getattr(ref_object, "commit", None)
    if isinstance(commit, dict):
        sha = commit.get("id") or commit.get("sha")
    elif commit is not None:
        sha = getattr(commit, "id", None) or getattr(commit, "sha", None)
    else:
        sha = getattr(ref_object, "id", None)
    if not sha:
        raise SourceRequestError(
            f"reference {getattr(ref_object, 'name', '?')} carried no commit SHA"
        )
    return str(sha)


def normalize_commit(obj: Any) -> CommitData:
    sha = str(getattr(obj, "id", None) or getattr(obj, "sha", ""))
    if not sha:
        raise SourceRequestError("commit object without full id")
    parents = getattr(obj, "parent_ids", None) or []
    return CommitData(
        sha=sha,
        short_id=getattr(obj, "short_id", None),
        title=getattr(obj, "title", None),
        author_name=getattr(obj, "author_name", None),
        author_email=getattr(obj, "author_email", None),
        authored_date=getattr(obj, "authored_date", None),
        committed_date=getattr(obj, "committed_date", None),
        message=getattr(obj, "message", None),
        parent_ids=[str(p) for p in parents],
    )


class GitLabSource:
    """Thin, retry-free wrapper; retry policy lives in the collector."""

    def __init__(
        self,
        url: str,
        token: str | None = None,
        *,
        timeout: float = 20.0,
        client: gitlab.Gitlab | None = None,
    ) -> None:
        self.url = url.rstrip("/")
        self.client = client or gitlab.Gitlab(
            self.url, private_token=token or None, timeout=timeout
        )

    def get_project(self, project_ref: str | int) -> ProjectHandle:
        try:
            project = self.client.projects.get(project_ref)
        except GitlabGetError as exc:
            raise SourceRequestError(
                f"project {project_ref!r} could not be resolved: {exc}",
                response_code=exc.response_code,
            ) from exc
        project_id = str(getattr(project, "id", project_ref))
        path = getattr(project, "path_with_namespace", None)
        return ProjectHandle(
            project_key=project_id,
            project_id=project_id,
            project_path=path,
            gl_project=project,
        )

    def _manager(self, project: ProjectHandle, kind: str) -> Any:
        if kind == BRANCH:
            return project.gl_project.branches
        if kind == TAG:
            return project.gl_project.tags
        raise ValueError(f"unknown ref kind: {kind!r}")

    def list_refs(self, project: ProjectHandle, kind: str) -> list[RefHead]:
        """List all refs of one category, following explicit pages."""
        manager = self._manager(project, kind)
        heads: list[RefHead] = []
        page = 1
        per_page = 100
        while True:
            items = manager.list(per_page=per_page, page=page)
            for item in items:
                heads.append(RefHead(name=str(item.name), sha=_commit_sha(item)))
            if len(items) < per_page:
                break
            page += 1
        heads.sort(key=lambda h: h.name)
        return heads

    def resolve_head(self, project: ProjectHandle, key: RefKey) -> str:
        """Perform the actual single-ref verification request (GET one ref).

        A 404 is translated to :class:`RefNotFound`; every other failure
        propagates as :class:`SourceRequestError`/the original gitlab error
        so callers can distinguish confirmed deletion from an unobserved ref.
        """
        manager = self._manager(project, key.kind)
        try:
            ref_object = manager.get(key.name)
        except GitlabGetError as exc:
            if exc.response_code == 404:
                raise RefNotFound(key, response_code=404) from exc
            raise SourceRequestError(
                f"GET {key.source_label} failed: {exc.error_message or exc}",
                response_code=exc.response_code,
            ) from exc
        return _commit_sha(ref_object)

    def list_commits_page(
        self,
        project: ProjectHandle,
        *,
        ref_name: str,
        page: int,
        per_page: int,
    ) -> list[CommitData]:
        """Fetch one commit page pinned to ``ref_name`` (a resolved SHA)."""
        items = project.gl_project.commits.list(
            ref_name=ref_name, page=page, per_page=per_page
        )
        return [normalize_commit(item) for item in items]
