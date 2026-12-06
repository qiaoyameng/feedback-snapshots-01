"""Round orchestration: resolve refs, page pinned chains, checkpoint, reconcile.

Core invariants enforced here (and by :class:`~daily_report.store.ReportStore`):

* A ref scan resolves its head once; the commit pages are then requested with
  ``ref_name=<resolved full SHA>`` so a concurrent force-push cannot move the
  chain being collected.  The resolved starting head and start page are
  persisted and reused on resume.
* Progress (``last_success_page``) is recorded only after the page batch is
  durable.  Restart therefore re-fetches at most the last saved page, and the
  idempotent batch write makes redelivery harmless.
* A ref missing from the roster is only marked ``deleted_confirmed`` when the
  actual GET of that ref returns 404.  Transport/5xx failures leave it as
  ``unobserved``.
* When a pinned continuation page cannot be fetched after retries, the scan is
  ``partial`` with the last successful page and missing range; a fresh head
  verification records the later-discovered current head as its own
  observation (the round's *ending head*).
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .gitlab_source import GitLabSource, ProjectHandle, RefNotFound
from .identity import (
    BRANCH,
    OBS_COMMITS_PAGE,
    OBS_DELETION_CHECK,
    OBS_HEAD_RECHECK,
    OBS_REF_LIST,
    OBS_REF_RESOLVE,
    OBS_SCAN_RESUME,
    STATUS_COMPLETE,
    STATUS_DELETED,
    STATUS_PARTIAL,
    STATUS_UNOBSERVED,
    TAG,
    RefKey,
)
from .store import ReportStore, utc_now_iso


class SimulatedCrash(Exception):
    """Raised by the crash hook to emulate interruption mid-round."""


@dataclass
class RoundSummary:
    round_id: str
    status: str
    scan_count: int
    complete: int
    partial: int
    deleted: int
    unobserved: int
    commits_in_round: int
    output_dir: str | None = None


class Collector:
    def __init__(
        self,
        source: GitLabSource,
        store: ReportStore,
        *,
        per_page: int = 20,
        max_pages: int = 500,
        max_attempts: int = 3,
        retry_base_delay: float = 0.05,
        sleeper: Callable[[float], None] = time.sleep,
        crash_after_page_save: int | None = None,
        crash_callback: Callable[[], None] | None = None,
    ) -> None:
        self.source = source
        self.store = store
        self.per_page = max(1, int(per_page))
        self.max_pages = int(max_pages)
        self.max_attempts = max(1, int(max_attempts))
        self.retry_base_delay = float(retry_base_delay)
        self.sleeper = sleeper
        self.crash_after_page_save = crash_after_page_save
        self.crash_callback = crash_callback
        self._crash_fired = False

    # ------------------------------------------------------------- public API

    def run(
        self,
        *,
        project_ref: str | int,
        round_id: str | None = None,
        reconcile: bool = True,
        write_report: bool = True,
        report_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        project = self.source.get_project(project_ref)
        self.store.upsert_project(
            project.project_key, project.project_id, project.project_path
        )
        rid = self.store.create_round(
            round_id,
            config={
                "source_url": self.source.url,
                "project_ref": str(project_ref),
                "project_key": project.project_key,
                "per_page": self.per_page,
                "max_attempts": self.max_attempts,
                "reconcile": reconcile,
                "started_at": utc_now_iso(),
            },
        )
        try:
            summary = self._run_round(rid, project, reconcile=reconcile)
        except SimulatedCrash:
            raise
        except Exception:
            self.store.finish_round(rid, "failed")
            raise

        self.store.finish_round(rid, summary["status"])

        report: dict[str, Any] | None = None
        if write_report:
            from .report import build_report, write_outputs

            report = build_report(self.store, rid, source_url=self.source.url)
            out_dir = (
                Path(report_dir)
                if report_dir is not None
                else self.store.path.parent / "reports" / rid
            )
            paths = write_outputs(report, out_dir)
            summary["output_dir"] = str(out_dir)
            summary["output_files"] = {name: str(path) for name, path in paths.items()}
            report["_output_files"] = summary["output_files"]
        summary["report"] = report
        return summary

    # ------------------------------------------------------------ round body

    def _run_round(
        self, rid: str, project: ProjectHandle, *, reconcile: bool
    ) -> dict[str, Any]:
        pk = project.project_key

        # 1) Discover the current roster via python-gitlab list managers.
        listed_keys: set[RefKey] = set()
        order = 0
        plan: list[RefKey] = []
        for kind in (BRANCH, TAG):
            heads = self._retry_request(
                rid=rid,
                project_key=pk,
                kind=kind,
                ref_name=None,
                obs_type=OBS_REF_LIST,
                page=None,
                action=lambda k=kind: self.source.list_refs(project, k),
                label=f"list {kind}s",
            )
            self.store.add_observation(
                rid,
                OBS_REF_LIST,
                pk,
                kind=kind,
                outcome="ok",
                http_status=200,
                request_path=f"/projects/{project.project_id}/repository/{kind}s",
            )
            for head in heads:
                key = RefKey(
                    project_key=pk,
                    kind=kind,
                    name=head.name,
                    project_id=project.project_id,
                    project_path=project.project_path,
                )
                listed_keys.add(key)
                plan.append(key)
                self.store.upsert_ref_registry(key, head.sha, rid)

        # 2) Scan every listed reference in a stable order (branches then tags,
        #    each sorted by full name).  Same-name branch/tag are distinct keys.
        scan_statuses: list[str] = []
        for key in plan:
            order += 1
            scan = self._scan_ref(
                rid, project, key, order, reconciliation=False
            )
            scan_statuses.append(scan["status"])
            order = int(scan["ref_order"])

        # 3) Reconcile registry refs that disappeared from the roster: issue
        #    the actual verification GET for each.  Only 404 => deleted.
        if reconcile:
            for reg in self.store.get_registry_refs(pk):
                key = RefKey(
                    project_key=pk,
                    kind=reg["kind"],
                    name=reg["name"],
                    project_id=project.project_id,
                    project_path=project.project_path,
                )
                if key in listed_keys:
                    continue
                order += 1
                scan = self._scan_ref(
                    rid, project, key, order, reconciliation=True
                )
                scan_statuses.append(scan["status"])

        counts = {
            STATUS_COMPLETE: 0,
            STATUS_PARTIAL: 0,
            STATUS_DELETED: 0,
            STATUS_UNOBSERVED: 0,
            "error": 0,
        }
        for status in scan_statuses:
            counts[status] = counts.get(status, 0) + 1
        if any(s in (STATUS_PARTIAL, STATUS_UNOBSERVED, "error") for s in scan_statuses):
            round_status = "partial"
        else:
            round_status = "completed"

        return {
            "round_id": rid,
            "status": round_status,
            "scan_count": len(scan_statuses),
            "complete": counts[STATUS_COMPLETE],
            "partial": counts[STATUS_PARTIAL],
            "deleted": counts[STATUS_DELETED],
            "unobserved": counts[STATUS_UNOBSERVED] + counts["error"],
            "commits_in_round": self.store.commit_row_count_for_round(rid),
        }

    # ------------------------------------------------------------- one ref

    def _scan_ref(
        self,
        rid: str,
        project: ProjectHandle,
        key: RefKey,
        ref_order: int,
        *,
        reconciliation: bool,
    ) -> dict[str, Any]:
        pk = key.project_key
        scan = self.store.ensure_scan(rid, key, ref_order)

        # A process that finished this scan before dying? Terminal scans are
        # simply reused; the report is built from durable facts.
        if scan["status"] in (STATUS_COMPLETE, STATUS_DELETED) and scan.get("start_head"):
            return scan

        resolve_type = OBS_DELETION_CHECK if reconciliation else OBS_REF_RESOLVE
        start_head = scan.get("start_head")

        if not start_head:
            start_head = self._resolve_or_record_missing(
                rid, project, key, resolve_type
            )
            if isinstance(start_head, dict):
                # Terminal scan row was written by the 404/error branch.
                return start_head
            obs = self.store.add_observation(
                rid,
                resolve_type,
                pk,
                kind=key.kind,
                ref_name=key.name,
                head_sha=start_head,
                outcome="ok",
                http_status=200,
                request_path=self._ref_path(project, key),
            )
            self.store.set_scan_start(
                rid, key, start_head=start_head, obs_seq=obs["seq"]
            )
        else:
            # Restart after the resolve (and possibly a page) was durable:
            # keep the original pinned head; mark the resume in the log.
            resume_obs = self.store.add_observation(
                rid,
                OBS_SCAN_RESUME,
                pk,
                kind=key.kind,
                ref_name=key.name,
                head_sha=start_head,
                outcome="ok",
                request_ref=start_head,
                error=(
                    f"resume from last confirmed page "
                    f"{scan.get('last_success_page') or 0}"
                ),
            )
            self.store.update_scan(rid, key, last_obs_seq=resume_obs["seq"])

        return self._paginate(rid, project, key, start_head)

    def _resolve_or_record_missing(
        self,
        rid: str,
        project: ProjectHandle,
        key: RefKey,
        obs_type: str,
    ) -> str | dict[str, Any]:
        """Resolve the ref head, recording 404/error terminal states."""
        pk = key.project_key
        try:
            head = self._retry_request(
                rid=rid,
                project_key=pk,
                kind=key.kind,
                ref_name=key.name,
                obs_type=obs_type,
                page=None,
                action=lambda: self.source.resolve_head(project, key),
                label=f"verify {key.source_label}",
            )
        except RefNotFound as exc:
            obs = self.store.add_observation(
                rid,
                obs_type,
                pk,
                kind=key.kind,
                ref_name=key.name,
                outcome="not_found",
                http_status=exc.response_code or 404,
                request_path=self._ref_path(project, key),
                error=str(exc),
            )
            self.store.update_scan(
                rid,
                key,
                status=STATUS_DELETED,
                end_head=None,
                first_obs_seq=obs["seq"],
                last_obs_seq=obs["seq"],
                error="actual reference verification returned 404; confirmed deleted",
            )
            self.store.mark_ref_deleted(key, rid)
            return self.store.get_scan(rid, key)  # type: ignore[return-value]
        except Exception as exc:  # transport / 5xx / anything non-404
            status_code = getattr(exc, "response_code", None)
            obs = self.store.add_observation(
                rid,
                obs_type,
                pk,
                kind=key.kind,
                ref_name=key.name,
                outcome="error",
                http_status=status_code,
                request_path=self._ref_path(project, key),
                error=f"{type(exc).__name__}: {exc}",
            )
            self.store.update_scan(
                rid,
                key,
                status=STATUS_UNOBSERVED,
                first_obs_seq=obs["seq"],
                last_obs_seq=obs["seq"],
                error=(
                    "reference verification did not succeed; "
                    "not treated as deletion: "
                    f"{type(exc).__name__}: {exc}"
                ),
            )
            return self.store.get_scan(rid, key)  # type: ignore[return-value]
        return head

    def _paginate(
        self,
        rid: str,
        project: ProjectHandle,
        key: RefKey,
        start_head: str,
    ) -> dict[str, Any]:
        pk = key.project_key
        scan = self.store.get_scan(rid, key)
        last_confirmed_page = int((scan or {}).get("last_success_page") or 0)
        page_no = last_confirmed_page + 1

        while page_no <= self.max_pages:
            try:
                commits = self._retry_request(
                    rid=rid,
                    project_key=pk,
                    kind=key.kind,
                    ref_name=key.name,
                    obs_type=OBS_COMMITS_PAGE,
                    page=page_no,
                    action=lambda p=page_no: self.source.list_commits_page(
                        project,
                        ref_name=start_head,
                        page=p,
                        per_page=self.per_page,
                    ),
                    label=f"commits {key.source_label} page {page_no}",
                )
            except Exception as exc:
                return self._handle_page_failure(
                    rid, project, key, start_head, page_no, exc
                )

            if not commits:
                # Empty page: the pinned chain is exhausted.
                self.store.update_scan(
                    rid,
                    key,
                    status=STATUS_COMPLETE,
                    end_head=start_head,
                    missing_pages_json=None,
                    missing_range=None,
                    error=None,
                )
                return self.store.get_scan(rid, key)  # type: ignore[return-value]

            page_dicts = [commit.to_dict() for commit in commits]
            batch = self.store.save_page_batch(
                rid,
                key,
                start_head,
                page_no,
                page_dicts,
                request_path=f"/projects/{project.project_id}/repository/commits",
            )

            # Durable page fact is committed above.  The progress checkpoint is
            # the next write; the crash hook deliberately sits in this window.
            if (
                self.crash_after_page_save is not None
                and page_no == self.crash_after_page_save
                and not self._crash_fired
            ):
                self._crash_fired = True
                if self.crash_callback is not None:
                    self.crash_callback()
                raise SimulatedCrash(
                    f"simulated interruption after persisting page {page_no} "
                    f"of {key.source_label}"
                )

            oldest_sha = commits[-1].sha
            self.store.advance_cursor(
                rid, key, page_no, oldest_sha, batch.seq
            )

            if len(commits) < self.per_page:
                self.store.update_scan(
                    rid,
                    key,
                    status=STATUS_COMPLETE,
                    end_head=start_head,
                    last_obs_seq=batch.seq,
                    missing_pages_json=None,
                    missing_range=None,
                    error=None,
                )
                return self.store.get_scan(rid, key)  # type: ignore[return-value]

            page_no += 1

        self.store.update_scan(
            rid,
            key,
            status=STATUS_PARTIAL,
            end_head=start_head,
            missing_pages_json=json.dumps([page_no]),
            missing_range=(
                f"page budget exhausted at page {self.max_pages}; "
                f"last successful page {last_confirmed_page}"
            ),
            error=f"more than max_pages={self.max_pages} pages for {key.source_label}",
        )
        return self.store.get_scan(rid, key)  # type: ignore[return-value]

    def _handle_page_failure(
        self,
        rid: str,
        project: ProjectHandle,
        key: RefKey,
        start_head: str,
        page_no: int,
        exc: Exception,
    ) -> dict[str, Any]:
        scan = self.store.get_scan(rid, key) or {}
        last_success = int(scan.get("last_success_page") or 0)
        error_text = f"{type(exc).__name__}: {exc}"
        missing_range = (
            f"第 {page_no} 页起的续页未能取得（缺失范围：page {page_no}+；"
            f"最后成功页：第 {last_success} 页；已确认起始头 {start_head}）"
        )
        self.store.update_scan(
            rid,
            key,
            status=STATUS_PARTIAL,
            end_head=start_head,
            missing_pages_json=json.dumps([page_no]),
            missing_range=missing_range,
            error=(
                f"page {page_no} failed after {self.max_attempts} attempt(s): "
                f"{error_text}"
            ),
        )

        # The chain we pinned cannot continue; independently re-check the ref
        # so a force-pushed current head is still recorded as a new observation.
        try:
            current_head = self._retry_request(
                rid=rid,
                project_key=key.project_key,
                kind=key.kind,
                ref_name=key.name,
                obs_type=OBS_HEAD_RECHECK,
                page=None,
                action=lambda: self.source.resolve_head(project, key),
                label=f"head recheck {key.source_label}",
            )
        except RefNotFound as nf:
            obs = self.store.add_observation(
                rid,
                OBS_HEAD_RECHECK,
                key.project_key,
                kind=key.kind,
                ref_name=key.name,
                outcome="not_found",
                http_status=404,
                request_path=self._ref_path(project, key),
                error=str(nf),
            )
            self.store.update_scan(
                rid,
                key,
                status=STATUS_DELETED,
                end_head=None,
                last_obs_seq=obs["seq"],
                error=(scan.get("error") or "")
                + "; subsequent head verification returned 404",
            )
            self.store.mark_ref_deleted(key, rid)
            return self.store.get_scan(rid, key)  # type: ignore[return-value]
        except Exception as rexc:
            status_code = getattr(rexc, "response_code", None)
            obs = self.store.add_observation(
                rid,
                OBS_HEAD_RECHECK,
                key.project_key,
                kind=key.kind,
                ref_name=key.name,
                outcome="error",
                http_status=status_code,
                request_path=self._ref_path(project, key),
                error=f"{type(rexc).__name__}: {rexc}",
            )
            self.store.update_scan(
                rid,
                key,
                last_obs_seq=obs["seq"],
                error=(scan.get("error") or "")
                + f"; head recheck also failed: {type(rexc).__name__}: {rexc}",
            )
            return self.store.get_scan(rid, key)  # type: ignore[return-value]

        obs = self.store.add_observation(
            rid,
            OBS_HEAD_RECHECK,
            key.project_key,
            kind=key.kind,
            ref_name=key.name,
            head_sha=current_head,
            outcome="ok",
            http_status=200,
            request_path=self._ref_path(project, key),
            error=(
                "current head differs from scanned starting head (force-push?)"
                if current_head != start_head
                else None
            ),
        )
        updates: dict[str, Any] = {"end_head": current_head, "last_obs_seq": obs["seq"]}
        if current_head != start_head:
            updates["error"] = (
                f"{scan.get('error') or ''}; 复核采到新引用头 {current_head} "
                f"(起始头 {start_head} 仍为本次分页锁定的旧链)"
            )
            self.store.upsert_ref_registry(key, current_head, rid)
        self.store.update_scan(rid, key, **updates)
        return self.store.get_scan(rid, key)  # type: ignore[return-value]

    # ------------------------------------------------------------- helpers

    def _retry_request(
        self,
        *,
        rid: str,
        project_key: str,
        kind: str | None,
        ref_name: str | None,
        obs_type: str,
        page: int | None,
        action: Callable[[], Any],
        label: str,
    ) -> Any:
        last_exc: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                return action()
            except RefNotFound:
                raise
            except Exception as exc:  # noqa: BLE001 - recorded and retried bounded
                last_exc = exc
                status_code = getattr(exc, "response_code", None)
                self.store.record_attempt(
                    rid,
                    project_key,
                    kind=kind,
                    ref_name=ref_name,
                    obs_type=obs_type,
                    page=page,
                    attempt=attempt,
                    outcome="error",
                    http_status=status_code,
                    error=f"{type(exc).__name__}: {exc}",
                )
                if attempt >= self.max_attempts:
                    break
                if self.retry_base_delay:
                    self.sleeper(self.retry_base_delay * (2 ** (attempt - 1)))
        assert last_exc is not None
        raise last_exc

    @staticmethod
    def _ref_path(project: ProjectHandle, key: RefKey) -> str:
        return (
            f"/projects/{project.project_id}/repository/"
            f"{key.kind}s/{key.name}"
        )
