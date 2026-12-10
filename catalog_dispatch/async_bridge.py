"""Asyncio front-end for :class:`CatalogCoordinator`.

The shared engine is thread-based (the underlying fetch runs on a worker
thread), while this bridge lets async tests and async callers await a
category result. Cancelling the awaiting asyncio task cancels the domain
subscription, so the same cancellation-isolation rules apply: the shared
request survives while another category is still waiting.
"""

from __future__ import annotations

import asyncio
from typing import Optional, Union

from .coordinator import CatalogCoordinator, Subscription
from .models import Category, FetchResponse, ShiftRecord
from .transport import Transport


class AsyncCatalogCoordinator:
    def __init__(self, transport: Optional[Transport] = None,
                 coordinator: Optional[CatalogCoordinator] = None,
                 clock=None, name: str = "catalog-dispatch-async"):
        self._coordinator = coordinator or CatalogCoordinator(
            transport=transport, clock=clock if clock is not None else _monotonic(),
            name=name,
        )

    @property
    def coordinator(self) -> CatalogCoordinator:
        return self._coordinator

    def begin_shift(self, label: Optional[str] = None, shift_id: Optional[str] = None) -> ShiftRecord:
        return self._coordinator.begin_shift(label=label, shift_id=shift_id)

    def audit(self):
        return self._coordinator.audit()

    def render_report(self) -> str:
        return self._coordinator.render_report()

    def confirmed_source(self, category: str):
        return self._coordinator.confirmed_source(category)

    def confirmed_result(self, category: str) -> Optional[FetchResponse]:
        return self._coordinator.confirmed_result(category)

    async def request(self, category: Union[str, Category],
                      link: Optional[str] = None,
                      base_url: Optional[str] = None,
                      url: Optional[str] = None,
                      shift: Optional[ShiftRecord] = None) -> FetchResponse:
        subscription = self._coordinator.request(
            category, link=link, base_url=base_url, url=url, shift=shift
        )
        loop = asyncio.get_running_loop()
        future: "asyncio.Future[FetchResponse]" = loop.create_future()

        def resolve_from_worker():
            if future.done():
                return
            if subscription.error is not None:
                future.set_exception(subscription.error)
            elif subscription.cancelled:
                future.cancel()
            else:
                future.set_result(subscription.result)

        def on_done(done_subscription: Subscription):
            loop.call_soon_threadsafe(resolve_from_worker)

        subscription.add_done_callback(on_done)
        if subscription.done.is_set():
            on_done(subscription)

        try:
            return await future
        except asyncio.CancelledError:
            if not subscription.cancelled:
                subscription.cancel("asyncio awaiting task was cancelled")
            raise

    async def wait_started(self, url: str, timeout: float = 5.0):
        return await asyncio.to_thread(self._coordinator.wait_for_started, url, timeout)

    async def wait_all_jobs(self, timeout: float = 5.0) -> bool:
        return await asyncio.to_thread(self._coordinator.wait_all_jobs, timeout)


def _monotonic():
    import time

    return time.monotonic
