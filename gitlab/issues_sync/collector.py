"""Resumable incremental issue collection built on python-gitlab."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from gitlab import client
from gitlab.issues_sync.store import (
    IssueRecord,
    IssueState,
    Observation,
    ObservationStatus,
    PageRecord,
    RunRecord,
    SourceWindow,
    StateStore,
)

__all__ = [
    "CollectionResult",
    "FetchedPage",
    "IssueCollector",
    "PageResult",
]


@dataclass(frozen=True)
class FetchedPage:
    project_id: str
    page: int
    records: tuple[IssueRecord, ...]
    next_page: int | None
    next_url: str | None


@dataclass(frozen=True)
class PageResult:
    project_id: str
    page: int
    next_page: int | None
    added_observations: int
    pending_iids: tuple[int, ...]
    committed: bool
    already_committed: bool = False
    confirmed: bool = False
    already_confirmed: bool = False


@dataclass(frozen=True)
class CollectionResult:
    run: RunRecord
    pages: tuple[PageResult, ...]
    pending: tuple[IssueState, ...]
    open: bool


class IssueCollector:
    """Collect project issues incrementally by ``updated_at``.

    The collector uses python-gitlab's list managers (and their
    :class:`gitlab.GitlabList` pagination) for every page request. It keeps the
    same URL building, authentication, pagination headers, and server-provided
    ``Link`` handling as a regular ``list()`` call.

    Page commits and page confirmations are intentionally separate:

    * :meth:`commit_page` stores observations and the page record.
    * :meth:`confirm_page` marks the page confirmed after the commit.

    If a process exits after a page commit but before confirmation, the page
    remains ``committed`` and is read again on the next run. Re-observed rows
    are deduplicated by ``(project, iid, updated_at, state)``, so replaying a
    page neither duplicates observations nor rolls back a confirmed state.
    """

    def __init__(
        self,
        gl: Any,
        store: StateStore,
        *,
        window: SourceWindow | None = None,
        per_page: int = 100,
    ) -> None:
        self.gl = gl
        self.store = store
        self.window = window if window is not None else SourceWindow()
        self.per_page = per_page

    # Run lifecycle ----------------------------------------------------------

    def begin_run(
        self, projects: Sequence[str | int], window: SourceWindow | None = None
    ) -> RunRecord:
        if window is None:
            window = self.store.saved_source_window() or self.window
        self.store.save_source_window(window)
        return self.store.open_run([str(project) for project in projects], window)

    def last_source_window(self) -> SourceWindow | None:
        return self.store.saved_source_window()

    # Page collection --------------------------------------------------------

    def collect(
        self, run_id: int, projects: Sequence[str | int] | None = None
    ) -> CollectionResult:
        """Collect all pages for a run, resuming committed-but-unconfirmed pages."""

        run = self.store.get_run(run_id)
        project_ids = (
            [str(project) for project in projects]
            if projects is not None
            else list(run.projects)
        )
        results: list[PageResult] = []

        for project_id in project_ids:
            if self.store.project_run_status(run.run_id, project_id) == "done":
                continue
            results.extend(self._collect_project(run, project_id))

        complete = self.store.run_is_complete(run.run_id)
        if complete:
            self.store.close_run(run.run_id)
        return CollectionResult(
            run=self.store.get_run(run.run_id),
            pages=tuple(results),
            pending=tuple(self.store.pending_issues()),
            open=not complete,
        )

    def resume(self, run_id: int | None = None) -> CollectionResult:
        """Resume the newest open run (or a specific run)."""

        if run_id is None:
            open_runs = self.store.open_runs()
            if not open_runs:
                raise LookupError("there is no open collection run to resume")
            run_id = open_runs[0].run_id
        return self.collect(run_id)

    def _collect_project(self, run: RunRecord, project_id: str) -> list[PageResult]:
        results: list[PageResult] = []

        # Pages committed before an interruption are replayed, not confirmed
        # from cached state: page content may have changed while we were down.
        # Resume at the earliest committed-but-unconfirmed page, using the
        # continuation URL saved with it.
        unconfirmed = self.store.unconfirmed_pages(run.run_id, project_id)
        fetched: FetchedPage | None = None
        if unconfirmed:
            first = unconfirmed[0]
            fetched = self.fetch_page(
                run,
                project_id,
                first.page,
                next_url=self._page_url(run, project_id, first.page),
            )
        else:
            last_page = self.store.last_confirmed_page(run.run_id, project_id)

            # If the last confirmed page was the last page, it was committed
            # but the process may have exited before marking the project done.
            last_record = self.store.get_page(run.run_id, project_id, last_page)
            if (
                last_record is not None
                and last_record.status == "confirmed"
                and last_record.next_page is None
            ):
                self.store.mark_project_done(run.run_id, project_id)
                return results

            fetched = self.fetch_page(
                run,
                project_id,
                last_page + 1,
                next_url=self._page_url(run, project_id, last_page + 1),
            )

        while True:
            assert fetched is not None  # for mypy
            committed = self.commit_page(run, project_id, fetched)
            result = self._confirm_result(run.run_id, committed)
            results.append(result)
            if fetched.next_page is None:
                self.store.mark_project_done(run.run_id, project_id)
                return results
            fetched = self.fetch_page(
                run,
                project_id,
                fetched.next_page,
                next_url=fetched.next_url,
            )

    def _page_url(
        self, run: RunRecord, project_id: str, page_number: int
    ) -> str | None:
        """Return the saved continuation URL that requests ``page_number``."""

        if page_number <= 1:
            return None
        previous = self.store.get_page(run.run_id, project_id, page_number - 1)
        if previous is None or previous.next_page != page_number:
            return None
        return previous.next_url

    # Explicit page steps ----------------------------------------------------

    def fetch_page(
        self,
        run: RunRecord,
        project_id: str,
        page_number: int,
        *,
        next_url: str | None = None,
    ) -> FetchedPage:
        """Fetch one page through python-gitlab without writing any state.

        ``get_next=False`` is essential: the returned list must expose the
        current page's ``X-Next-Page`` and continuation URL without iterating
        into the following page.

        When ``next_url`` is available, it is used as the request URL. The
        saved continuation URL already carries the original source window and
        ordering, so pagination continues exactly where it left off.
        """

        project = self.gl.projects.get(str(project_id), lazy=True)
        manager = project.issues
        query = dict(run.window.as_query())
        query["per_page"] = self.per_page
        query.setdefault("order_by", "updated_at")
        query.setdefault("sort", "asc")
        if next_url is None:
            query["page"] = page_number
            url = self.gl._build_url(manager.path)
        else:
            query.pop("page", None)
            url = next_url

        gitlab_list = client.GitlabList(
            self.gl,
            url,
            query,
            get_next=False,
        )
        objects = [
            manager._obj_cls(manager, item, created_from_list=True)
            for item in gitlab_list._data
        ]
        records = tuple(
            IssueRecord(
                iid=int(issue.iid),
                state=str(issue.state),
                updated_at=issue.updated_at,
            )
            for issue in objects
        )
        return FetchedPage(
            project_id=str(project_id),
            page=page_number,
            records=records,
            next_page=gitlab_list.next_page,
            next_url=gitlab_list._next_url,
        )

    def commit_page(
        self, run: RunRecord, project_id: str, fetched: FetchedPage
    ) -> PageResult:
        """Persist a page's observations and page record in one transaction."""

        prior = self.store.get_page(run.run_id, str(project_id), fetched.page)
        already_committed = prior is not None and prior.status == "committed"
        commit = self.store.commit_page(
            run.run_id,
            str(project_id),
            fetched.page,
            fetched.records,
            next_page=fetched.next_page,
            next_url=fetched.next_url,
        )
        return PageResult(
            project_id=str(project_id),
            page=fetched.page,
            next_page=fetched.next_page,
            added_observations=commit.added_observations,
            pending_iids=commit.pending_iids,
            committed=True,
            already_committed=already_committed,
        )

    def _confirm_result(self, run_id: int, result: PageResult) -> PageResult:
        confirmed = self.store.confirm_page(run_id, result.project_id, result.page)
        return PageResult(
            project_id=result.project_id,
            page=result.page,
            next_page=result.next_page,
            added_observations=result.added_observations,
            pending_iids=result.pending_iids,
            committed=True,
            already_committed=result.already_committed,
            confirmed=confirmed,
            already_confirmed=not confirmed,
        )

    # Confirmation -----------------------------------------------------------

    def confirm_page(self, run_id: int, project_id: str, page: int) -> bool:
        """Confirm a page. Returns ``False`` if it was already confirmed."""

        return self.store.confirm_page(run_id, str(project_id), page)

    def confirm_issue(
        self,
        run_id: int,
        project_id: str,
        iid: int,
        *,
        state: str | None = None,
    ) -> IssueState:
        """Look up a single issue and confirm the state returned by GitLab.

        When ``state`` is supplied, the lookup result must match it. Only the
        lookup's own ``updated_at`` can replace an existing confirmed state.
        """

        project = self.gl.projects.get(str(project_id), lazy=True)
        issue = project.issues.get(int(iid))
        fetched_state = str(issue.state)
        if state is not None and fetched_state != state:
            raise ValueError(
                f"issue {project_id}#{iid} is {fetched_state!r}, not {state!r}"
            )
        return self.store.apply_get(
            run_id,
            str(project_id),
            int(iid),
            state=fetched_state,
            updated_at=issue.updated_at,
        )

    # Inspect results --------------------------------------------------------

    def observations(self, project_id: str, iid: int) -> list[Observation]:
        return self.store.observations_for(str(project_id), int(iid))

    def pending_issues(self, project_id: str | None = None) -> list[IssueState]:
        return self.store.pending_issues(project_id)

    def page_records(
        self, run_id: int, project_id: str | None = None
    ) -> list[PageRecord]:
        return self.store.pages_for(run_id, project_id)

    def issue_states(
        self, run_id: int, project_id: str | None = None
    ) -> list[IssueState]:
        observations = self.store.observations_for_run(run_id, project_id)
        seen: set[tuple[str, int]] = set()
        states: list[IssueState] = []
        for observation in observations:
            key = (observation.project_id, observation.iid)
            if key in seen:
                continue
            seen.add(key)
            state = self.store.get_issue(*key)
            if state is not None:
                states.append(state)
        return states

    def reconcile_pending(self, run_id: int) -> list[IssueState]:
        """Confirm pending issues through single-issue lookups.

        Each pending issue is fetched by its project and IID. Only the lookup's
        own timestamp can replace a confirmed selection.
        """

        pending = self.store.pending_issues()
        for issue in pending:
            self.confirm_issue(run_id, issue.project_id, issue.iid)
        return self.store.pending_issues()

    @staticmethod
    def status_of(observation: Observation) -> ObservationStatus:
        return observation.status
