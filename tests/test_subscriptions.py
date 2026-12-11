import asyncio
import functools

import pytest

from databases import Database
from databases.subscriptions import (
    DAILY,
    ROUTE,
    OrderLedger,
    SubscriptionService,
)

DAY_3 = "2026-12-03"
DAY_4 = "2026-12-04"
EAST = "east"
WEST = "west"


def async_adapter(wrapped_func):
    @functools.wraps(wrapped_func)
    def run_sync(*args, **kwargs):
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(wrapped_func(*args, **kwargs))
        finally:
            loop.close()

    return run_sync


@pytest.fixture
def database_url(tmp_path):
    return f"sqlite+aiosqlite:///{tmp_path / 'subscriptions.db'}"


async def _service_with_initial_orders(database_url):
    database = Database(database_url)
    await database.connect()
    service = SubscriptionService(database)
    await service.create_all()

    # Day 3: E is originally booked on the east line (4), F on west (6).
    await service.place(DAY_3, "E", EAST, 4)
    await service.place(DAY_3, "F", WEST, 6)
    await service.refresh(DAY_3, reason="initial")

    # Day 4 already produced 2 items; it must never be re-published.
    await service.place(DAY_4, "G", EAST, 2)
    await service.refresh(DAY_4, reason="initial")
    return database, service


@async_adapter
async def test_change_collapses_to_two_events_with_zero_east_line(database_url):
    database, service = await _service_with_initial_orders(database_url)
    try:
        # Late re-route: E moves to the west line and becomes 5 items.
        await service.change(DAY_3, "E", WEST, 5)
        await service.refresh(DAY_3, reason="change")

        daily_row = await service.products.daily(DAY_3)
        assert daily_row["total_quantity"] == 11
        assert daily_row["event_count"] == 2

        east_row = await service.products.route(DAY_3, EAST)
        west_row = await service.products.route(DAY_3, WEST)
        assert (east_row["total_quantity"], east_row["event_count"]) == (0, 0)
        assert (west_row["total_quantity"], west_row["event_count"]) == (11, 2)

        # Re-running the refresh with no new events cannot accumulate twice.
        await service.refresh(DAY_3, reason="redrive")
        east_row = await service.products.route(DAY_3, EAST)
        west_row = await service.products.route(DAY_3, WEST)
        assert (east_row["total_quantity"], east_row["event_count"]) == (0, 0)
        assert (west_row["total_quantity"], west_row["event_count"]) == (11, 2)

        # The other business day is untouched by the day-3 re-publication.
        day4 = await service.products.daily(DAY_4)
        assert (day4["total_quantity"], day4["event_count"]) == (2, 1)
    finally:
        await database.disconnect()


@async_adapter
async def test_legacy_view_uses_first_valid_route(database_url):
    database, service = await _service_with_initial_orders(database_url)
    try:
        await service.change(DAY_3, "E", WEST, 5)
        await service.refresh(DAY_3, reason="change")

        # Legacy (date, route, original order ref, quantity) view still finds
        # E = 4 under the route of its first valid event, the east line.
        east_view = await service.ledger.original_route_view(DAY_3, EAST)
        assert [dict(row) for row in east_view] == [
            {
                "business_date": DAY_3,
                "route": EAST,
                "order_ref": "E",
                "quantity": 4,
            }
        ]

        west_view = await service.ledger.original_route_view(DAY_3, WEST)
        assert [row["order_ref"] for row in west_view] == ["F"]
        assert west_view[0]["quantity"] == 6
    finally:
        await database.disconnect()


@async_adapter
async def test_report_keeps_before_after_and_withdrawn_versions(database_url):
    database, service = await _service_with_initial_orders(database_url)
    try:
        await service.change(DAY_3, "E", WEST, 5)
        await service.refresh(DAY_3, reason="change")
        await service.withdraw(DAY_3, "F")
        await service.refresh(DAY_3, reason="withdraw")

        daily_history = await service.products.history(DAILY, DAY_3)
        assert [row["reason"] for row in daily_history] == [
            "initial",
            "change",
            "withdraw",
        ]
        assert [row["total_quantity"] for row in daily_history] == [10, 11, 5]
        assert all(row["confirmed"] for row in daily_history)

        west_history = await service.products.history(ROUTE, DAY_3, WEST)
        assert [row["total_quantity"] for row in west_history] == [6, 11, 5]

        east_history = await service.products.history(ROUTE, DAY_3, EAST)
        assert [row["total_quantity"] for row in east_history] == [4, 0, 0]
    finally:
        await database.disconnect()


@async_adapter
async def test_withdraw_f_only_and_duplicate_events_do_not_resurrect(database_url):
    database, service = await _service_with_initial_orders(database_url)
    try:
        change_id = await service.change(DAY_3, "E", WEST, 5)
        await service.refresh(DAY_3, reason="change")
        withdraw_id = await service.withdraw(DAY_3, "F")
        await service.refresh(DAY_3, reason="withdraw")

        west_row = await service.products.route(DAY_3, WEST)
        assert (west_row["total_quantity"], west_row["event_count"]) == (5, 1)
        daily_row = await service.products.daily(DAY_3)
        assert (daily_row["total_quantity"], daily_row["event_count"]) == (5, 1)

        # Re-delivering the same change / withdrawal events is a no-op:
        # F must not come back and E must not re-enter the east line.
        ledger = OrderLedger(database)
        assert await ledger.append(change_id, DAY_3, "E", "change", WEST, 5) is False
        assert await ledger.append(withdraw_id, DAY_3, "F", "withdraw") is False
        await service.refresh(DAY_3, reason="duplicate-redrive")

        west_row = await service.products.route(DAY_3, WEST)
        east_row = await service.products.route(DAY_3, EAST)
        assert (west_row["total_quantity"], west_row["event_count"]) == (5, 1)
        assert (east_row["total_quantity"], east_row["event_count"]) == (0, 0)
        positions = {
            row["order_ref"]: row
            for row in await service.ledger.positions(DAY_3)
        }
        assert positions["E"]["status"] == "active"
        assert positions["F"]["status"] == "withdrawn"
    finally:
        await database.disconnect()


@async_adapter
async def test_recovery_after_one_product_unconfirmed(database_url):
    database, service = await _service_with_initial_orders(database_url)
    try:
        await service.change(DAY_3, "E", WEST, 5)
        # Failure: daily product is committed and readable, route product is
        # left unconfirmed.
        await service.refresh(DAY_3, reason="change", confirm=False)

        daily_row = await service.products.daily(DAY_3)
        assert daily_row["confirmed"] is True
        assert daily_row["total_quantity"] == 11
        daily_version = daily_row["version"]

        route_rows = await service.products.routes(DAY_3)
        assert {row["route"]: row["confirmed"] for row in route_rows} == {
            EAST: False,
            WEST: False,
        }
        assert {row["route"]: row["total_quantity"] for row in route_rows} == {
            EAST: 0,
            WEST: 11,
        }

        # Recovery only redoes the unconfirmed route product.
        await service.recover(DAY_3)

        daily_row = await service.products.daily(DAY_3)
        assert daily_row["version"] == daily_version
        assert daily_row["confirmed"] is True

        route_rows = await service.products.routes(DAY_3)
        assert all(row["confirmed"] for row in route_rows)
        assert {row["route"]: row["total_quantity"] for row in route_rows} == {
            EAST: 0,
            WEST: 11,
        }

        result = await service.verify(DAY_3)
        assert result["consistent"] is True

        # Recovering again performs no work and adds no updates.
        versions_before = [
            row["version"] for row in await service.products.history(ROUTE, DAY_3, WEST)
        ]
        await service.recover(DAY_3)
        versions_after = [
            row["version"] for row in await service.products.history(ROUTE, DAY_3, WEST)
        ]
        assert versions_before == versions_after

        # The abandoned snapshots survive in history as unconfirmed.
        west_history = await service.products.history(ROUTE, DAY_3, WEST)
        assert [row["confirmed"] for row in west_history] == [
            True,
            False,
            True,
        ]
    finally:
        await database.disconnect()


@async_adapter
async def test_other_day_is_never_republished(database_url):
    database, service = await _service_with_initial_orders(database_url)
    try:
        await service.change(DAY_3, "E", WEST, 5)
        await service.refresh(DAY_3, reason="change")
        await service.recover(DAY_3)

        day4_history = await service.products.history(DAILY, DAY_4)
        assert len(day4_history) == 1
        assert day4_history[0]["total_quantity"] == 2
        assert day4_history[0]["confirmed"] is True
    finally:
        await database.disconnect()
