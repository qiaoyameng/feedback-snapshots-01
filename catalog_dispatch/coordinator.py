"""Shared-detail dispatch coordinator.

Semantics implemented here (the story's rules):

* Several categories waiting on the same resolved detail address share ONE
  underlying request (single-flight coalescing); the actual fetch log has one
  entry per resolved address per round.
* Cancelling one category subscription only removes that waiter. The shared
  request keeps running and every remaining category is delivered on the same
  original request/response.
* When every waiter has cancelled, a response arriving late is recorded as an
  orphan of the shift that started the request and never enters the new
  shift's records or confirmed sources.
* Confirmations (category -> resolved source/material) persist across shift
  boundaries. A later shift that only re-receives an already confirmed
  relationship issues no new request; a cancelled category that re-requests
  in the next shift (a reissue) starts exactly one new fetch, and the round's
  new-request count equals the number of addresses that still have waiters.
"""

from __future__ import annotations

import itertools
import threading
import time
import uuid
from typing import Callable, Dict, List, Optional, Union

from .links import address_key
from .models import (
    AuditReport,
    CancelRecord,
    Category,
    Confirmation,
    FetchRecord,
    FetchResponse,
    OrphanRecord,
    ShiftRecord,
)
from .transport import CallableTransport, ScriptedTransport, Transport


class Subscription:
    """A single category's waiting slot on a shared detail request."""

    def __init__(self, coordinator, category_id, key, url, shift):
        self._coordinator = coordinator
        self.category = category_id
        self.key = key
        self.url = url
        self.shift = shift
        self.seq = coordinator._next_seq()
        self.requested_at = coordinator.clock()
        self.done = threading.Event()
        self.cancelled = False
        self.cancelled_at: Optional[float] = None
        self.cancel_order: Optional[int] = None
        self.result: Optional[FetchResponse] = None
        self.error: Optional[BaseException] = None
        self.job: Optional["FetchJob"] = None
        self._callbacks: List[Callable[["Subscription"], None]] = []
        self._callbacks_lock = threading.Lock()

    def add_done_callback(self, callback):
        with self._callbacks_lock:
            self._callbacks.append(callback)
        if self.done.is_set():
            self._invoke_callbacks()

    def _invoke_callbacks(self):
        with self._callbacks_lock:
            callbacks = list(self._callbacks)
        for callback in callbacks:
            try:
                callback(self)
            except Exception:  # noqa: BLE001 - observers must not break delivery
                pass

    def cancel(self, reason: str = "") -> bool:
        return self._coordinator._cancel_subscription(self, reason)

    def wait(self, timeout: Optional[float] = None) -> Optional[FetchResponse]:
        self.done.wait(timeout)
        return self.result

    def wait_result(self, timeout: Optional[float] = None) -> FetchResponse:
        if not self.done.wait(timeout):
            raise TimeoutError("timed out waiting for %s" % self.url)
        if self.error is not None:
            raise self.error
        if self.cancelled:
            raise CancelledError(self.category, self.url)
        return self.result

    @property
    def succeeded(self):
        return self.done.is_set() and not self.cancelled and self.error is None and self.result is not None

    def __repr__(self):
        state = "cancelled" if self.cancelled else ("done" if self.done.is_set() else "waiting")
        return "<Subscription %s category=%s url=%s %s>" % (self.seq, self.category, self.url, state)


class CancelledError(RuntimeError):
    """Raised when a waiting category retrieves a cancelled subscription."""

    def __init__(self, category, url):
        super().__init__("category %r cancelled waiting for %s" % (category, url))
        self.category = category
        self.url = url


class FetchJob:
    """One underlying shared request for one resolved address."""

    def __init__(self, coordinator, key, url, shift):
        self.id = "job-%s" % uuid.uuid4().hex[:12]
        self.key = key
        self.url = url
        self.shift = shift
        self.started_at = coordinator.clock()
        self.finished_at: Optional[float] = None
        self.started_event = threading.Event()
        self.completed_event = threading.Event()
        self.subscriptions: List[Subscription] = []
        self.status = "in_flight"
        self.response: Optional[FetchResponse] = None
        self.error: Optional[BaseException] = None
        self.fetch_record: Optional[FetchRecord] = None
        self.thread: Optional[threading.Thread] = None

    def active_subscriptions(self):
        return [sub for sub in self.subscriptions if not sub.cancelled]


class CatalogCoordinator:
    """Coordinates shared detail fetches across categories and shifts."""

    def __init__(self, transport: Optional[Transport] = None,
                 clock: Callable[[], float] = time.monotonic,
                 name: str = "catalog-dispatch"):
        self.name = name
        if transport is None:
            transport = ScriptedTransport()
        elif callable(transport) and not hasattr(transport, "fetch"):
            transport = CallableTransport(transport)
        self.transport: Transport = transport
        self.clock = clock
        self._lock = threading.RLock()
        self._seq_counter = itertools.count(1)
        self._cancel_counter = itertools.count(1)
        self._job_counter = itertools.count(1)
        self._shift_counter = itertools.count(1)

        self.shifts: List[ShiftRecord] = []
        self.current_shift: ShiftRecord = self._new_shift("shift-1", "第一班次", start=True)

        self.jobs: Dict[str, FetchJob] = {}
        self._active_by_key: Dict[str, FetchJob] = {}
        self.actual_fetches: List[FetchRecord] = []
        self.cancellations: List[CancelRecord] = []
        self.orphaned_late_bodies: List[OrphanRecord] = []
        self.relationships: Dict[str, Confirmation] = {}
        self.confirmation_history: List[Confirmation] = []

    # ------------------------------------------------------------------ shifts

    def _next_seq(self):
        return next(self._seq_counter)

    def _new_shift(self, shift_id: str, label: str, start: bool = False) -> ShiftRecord:
        shift = ShiftRecord(id=shift_id, label=label, started_at=self.clock())
        self.shifts.append(shift)
        if start:
            self.current_shift = shift
        return shift

    def begin_shift(self, label: Optional[str] = None, shift_id: Optional[str] = None) -> ShiftRecord:
        """Close the current shift ledger and open a new one."""
        with self._lock:
            previous = self.current_shift
            previous.closed_at = self.clock()
            number = next(self._shift_counter) + 1
            new_id = shift_id or "shift-%d" % number
            new_label = label or ("第%d班次" % number)
            shift = ShiftRecord(id=new_id, label=new_label, started_at=self.clock())
            self.shifts.append(shift)
            self.current_shift = shift
            return shift

    # ----------------------------------------------------------------- requests

    def request(self, category: Union[str, Category],
                link: Optional[str] = None,
                base_url: Optional[str] = None,
                url: Optional[str] = None,
                shift: Optional[ShiftRecord] = None) -> Subscription:
        """Register a category waiting on a detail address.

        The address is the resolved key: ``url`` wins, otherwise ``link`` is
        resolved against ``base_url`` (or the category's own ``base_url``).
        Concurrent requests for the same resolved key join the in-flight
        shared job instead of issuing another fetch.
        """
        if isinstance(category, Category):
            category_id = category.id
            base_url = base_url or category.base_url
        else:
            category_id = str(category)

        key = address_key(base_url=base_url, link=link, url=url)
        target_shift = shift or self.current_shift

        with self._lock:
            job = self._active_by_key.get(key)
            if job is None or job.status != "in_flight":
                job = self._start_job_locked(key, target_shift)
            subscription = Subscription(self, category_id, key, key, target_shift)
            subscription.job = job
            job.subscriptions.append(subscription)
            record = job.fetch_record
            if record is not None and category_id not in record.waiters_at_start:
                record.waiters_at_start.append(category_id)
            record.shared = len(job.subscriptions) > 1 or record.shared
            return subscription

    def fetch(self, category: Union[str, Category],
              link: Optional[str] = None,
              base_url: Optional[str] = None,
              url: Optional[str] = None,
              shift: Optional[ShiftRecord] = None,
              timeout: Optional[float] = None) -> FetchResponse:
        """Register a category and block until its material is delivered."""
        subscription = self.request(
            category, link=link, base_url=base_url, url=url, shift=shift)
        return subscription.wait_result(timeout=timeout)

    def _start_job_locked(self, key: str, shift: ShiftRecord) -> FetchJob:
        job_number = next(self._job_counter)
        job = FetchJob(self, key, key, shift)
        self.jobs[job.id] = job
        self._active_by_key[key] = job

        record = FetchRecord(
            seq=self._next_seq(),
            job_id=job.id,
            shift_id=shift.id,
            key=key,
            url=key,
            started_at=self.clock(),
            status="in_flight",
            waiters_at_start=[],
        )
        job.fetch_record = record
        shift.fetch_records.append(record)
        self.actual_fetches.append(record)

        thread = threading.Thread(
            target=self._run_job, args=(job,),
            name="catalog-fetch-%s" % job_number, daemon=True,
        )
        job.thread = thread
        thread.start()
        return job

    def _run_job(self, job: FetchJob):
        job.started_event.set()
        try:
            response = self.transport.fetch(job.url)
            self._complete_job(job, response=response)
        except BaseException as exc:  # noqa: BLE001 - propagate to waiters
            self._complete_job(job, error=exc)

    # -------------------------------------------------------------- completion

    def _complete_job(self, job: FetchJob, response: Optional[FetchResponse] = None,
                      error: Optional[BaseException] = None):
        with self._lock:
            job.finished_at = self.clock()
            job.response = response
            job.error = error
            record = job.fetch_record
            active = job.active_subscriptions()
            active_categories = [sub.category for sub in active]
            if record is not None:
                record.finished_at = job.finished_at
                record.waiters_at_completion = active_categories

            if self._active_by_key.get(job.key) is job:
                del self._active_by_key[job.key]

            if error is not None:
                job.status = "failed"
                if record is not None:
                    record.status = "failed"
                    record.error = "%s: %s" % (type(error).__name__, error)
                for subscription in active:
                    subscription.error = error
                    subscription.done.set()
                    subscription._invoke_callbacks()
                job.completed_event.set()
                return

            assert response is not None
            job.status = "delivered" if active else "orphaned"

            if record is not None:
                record.status = "delivered" if active else "orphaned_late"
                record.material = response.material_id
                record.status_code = response.status

            if active:
                for subscription in active:
                    subscription.result = response
                    subscription.done.set()
                    reissued = self._is_reissue(subscription, job) or self._had_prior_cancel(
                        subscription.category, job.key, subscription.shift.id
                    )
                    confirmation = Confirmation(
                        category=subscription.category,
                        key=job.key,
                        url=job.url,
                        material=response.material_id,
                        confirmed_at=self.clock(),
                        shift_id=subscription.shift.id,
                        seq=self._next_seq(),
                        reissued=reissued,
                        response=response,
                    )
                    subscription.shift.confirmations.append(confirmation)
                    self.confirmation_history.append(confirmation)
                    self.relationships[subscription.category] = confirmation
                    subscription._invoke_callbacks()
            else:
                orphan = OrphanRecord(
                    seq=self._next_seq(),
                    job_id=job.id,
                    originating_shift=job.shift.id,
                    key=job.key,
                    url=job.url,
                    arrived_at=job.finished_at,
                    material=response.material_id,
                    note="all waiters cancelled before the response arrived; "
                         "late body is kept out of later shift records",
                )
                self.orphaned_late_bodies.append(orphan)
                job.shift.late_bodies.append(orphan)

            job.completed_event.set()

    def _is_reissue(self, subscription: Subscription, job: FetchJob) -> bool:
        previous = self.relationships.get(subscription.category)
        if previous is None:
            return False
        return previous.url == job.url and previous.shift_id != subscription.shift.id

    def _had_prior_cancel(self, category: str, key: str, shift_id: str) -> bool:
        return any(
            record.category == category
            and record.key == key
            and record.shift_id != shift_id
            for record in self.cancellations
        )

    # ----------------------------------------------------------------- cancel

    def _cancel_subscription(self, subscription: Subscription, reason: str) -> bool:
        with self._lock:
            if subscription.cancelled or subscription.done.is_set():
                return False
            subscription.cancelled = True
            subscription.cancelled_at = self.clock()
            subscription.cancel_order = next(self._cancel_counter)

            job = subscription.job
            remaining = job.active_subscriptions() if job is not None else []
            remaining_count = len(remaining)
            continued = job is not None and job.status == "in_flight" and remaining_count > 0

            cancel_record = CancelRecord(
                seq=self._next_seq(),
                category=subscription.category,
                key=subscription.key,
                url=subscription.url,
                shift_id=subscription.shift.id,
                cancelled_at=subscription.cancelled_at,
                order=subscription.cancel_order,
                remaining_waiters=remaining_count,
                shared_request_continued=continued,
                job_id=job.id if job else "",
                reason=reason,
            )
            subscription.shift.cancellations.append(cancel_record)
            self.cancellations.append(cancel_record)

            subscription.done.set()
            subscription._invoke_callbacks()
            return True

    # ------------------------------------------------------------------ queries

    def confirmed_source(self, category: str) -> Optional[Confirmation]:
        return self.relationships.get(category)

    def confirmed_result(self, category: str) -> Optional[FetchResponse]:
        confirmation = self.relationships.get(category)
        return confirmation.response if confirmation is not None else None

    def wait_for_started(self, url: str, timeout: float = 5.0) -> Optional[FetchJob]:
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                job = self._active_by_key.get(url)
                if job is not None and job.started_event.is_set():
                    return job
                for candidate in self.jobs.values():
                    if candidate.url == url and candidate.started_event.is_set():
                        return candidate
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.005)

    def wait_all_jobs(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        with self._lock:
            jobs = list(self.jobs.values())
        for job in jobs:
            remaining = max(0.0, deadline - time.monotonic())
            if not job.completed_event.wait(remaining):
                return False
        return True

    def audit(self, include_transport_calls: bool = True) -> AuditReport:
        with self._lock:
            transport_calls = []
            if include_transport_calls and hasattr(self.transport, "call_records"):
                transport_calls = self.transport.call_records()
            return AuditReport(
                generated_at=self.clock(),
                current_shift_id=self.current_shift.id,
                shifts=list(self.shifts),
                actual_fetches=list(self.actual_fetches),
                cancellations=list(self.cancellations),
                relationships=dict(self.relationships),
                orphaned_late_bodies=list(self.orphaned_late_bodies),
                transport_calls=transport_calls,
            )

    def render_report(self) -> str:
        return self.audit().render_text()

    def close(self):
        self.wait_all_jobs(timeout=1.0)


RequestCoalescer = CatalogCoordinator
SharedRequestCoordinator = CatalogCoordinator
FetchCoordinator = CatalogCoordinator
InventoryCoordinator = CatalogCoordinator
CatalogService = CatalogCoordinator
DispatchCoordinator = CatalogCoordinator
