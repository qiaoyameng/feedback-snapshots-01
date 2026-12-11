import typing

import sqlalchemy

from databases import Database
from databases.subscriptions.ledger import OrderLedger
from databases.subscriptions.schema import (
    daily_totals,
    projection_versions,
    route_totals,
)

DAILY = "daily"
ROUTE = "route"


class SubscriptionProducts:
    """
    The two queryable subscription products, both derived from the same
    folded order state:

    * daily product: one current row per business date
    * route product: one current row per (business date, route)

    Every refresh replaces the affected rows in full and appends a version
    snapshot to ``projection_versions``. A row is only marked ``confirmed``
    once its version snapshot has been durably written, which lets a
    half-finished refresh (one product readable, the other unconfirmed) be
    rolled forward consistently on recovery.
    """

    def __init__(self, database: Database, ledger: OrderLedger) -> None:
        self.database = database
        self.ledger = ledger

    async def refresh(
        self, business_date: str, *, reason: str, confirm: bool = True
    ) -> typing.Dict[str, int]:
        """
        Rebuild both products for one business date and return their new
        version numbers.

        The two products are committed in separate transactions to model a
        two-phase publication: the daily product is committed first and is
        immediately readable, then the route product is confirmed. Pass
        ``confirm=False`` to simulate a failure in which the daily product is
        already readable while the route product is left unconfirmed.
        """
        async with self.database.transaction():
            await self.ledger.refresh_positions(business_date)
            positions = await self._active_positions(business_date)
            daily_version = await self._refresh_daily(
                business_date, positions, reason, True
            )

        async with self.database.transaction():
            route_version = await self._refresh_route(
                business_date, positions, reason, confirm
            )
        return {DAILY: daily_version, ROUTE: route_version}

    async def _active_positions(
        self, business_date: str
    ) -> typing.List[typing.Mapping]:
        return [
            position
            for position in await self.ledger.positions(business_date)
            if position["status"] == "active"
        ]

    async def _refresh_daily(
        self,
        business_date: str,
        positions: typing.List[typing.Mapping],
        reason: str,
        confirm: bool,
    ) -> int:
        total_quantity = sum(position["quantity"] for position in positions)
        event_count = len(positions)
        version = await self._next_version(DAILY, business_date, None)

        await self.database.execute(
            daily_totals.delete().where(
                daily_totals.c.business_date == business_date
            )
        )
        await self.database.execute(
            daily_totals.insert(),
            values={
                "business_date": business_date,
                "total_quantity": total_quantity,
                "event_count": event_count,
                "version": version,
                "confirmed": confirm,
            },
        )
        await self._snapshot(
            DAILY,
            business_date,
            None,
            version,
            total_quantity,
            event_count,
            reason,
            confirm,
        )
        return version

    async def _refresh_route(
        self,
        business_date: str,
        positions: typing.List[typing.Mapping],
        reason: str,
        confirm: bool,
    ) -> int:
        aggregates: typing.Dict[str, typing.Dict[str, int]] = {}
        for position in positions:
            bucket = aggregates.setdefault(
                position["current_route"], {"total_quantity": 0, "event_count": 0}
            )
            bucket["total_quantity"] += position["quantity"]
            bucket["event_count"] += 1

        # Keep routes that have gone to zero (e.g. the old east line after an
        # order is re-routed) so subscribers still read an explicit zero.
        known_routes = await self.database.fetch_all(
            sqlalchemy.select(projection_versions.c.route)
            .where(
                projection_versions.c.projection == ROUTE,
                projection_versions.c.business_date == business_date,
            )
            .distinct()
        )
        for row in known_routes:
            route_name = row[0]
            if route_name is not None:
                aggregates.setdefault(
                    route_name, {"total_quantity": 0, "event_count": 0}
                )

        await self.database.execute(
            route_totals.delete().where(
                route_totals.c.business_date == business_date
            )
        )
        version = 0
        for route in sorted(aggregates):
            version = await self._next_version(ROUTE, business_date, route)
            await self.database.execute(
                route_totals.insert(),
                values={
                    "business_date": business_date,
                    "route": route,
                    "total_quantity": aggregates[route]["total_quantity"],
                    "event_count": aggregates[route]["event_count"],
                    "version": version,
                    "confirmed": confirm,
                },
            )
            await self._snapshot(
                ROUTE,
                business_date,
                route,
                version,
                aggregates[route]["total_quantity"],
                aggregates[route]["event_count"],
                reason,
                confirm,
            )
        return version

    async def _next_version(
        self, projection: str, business_date: str, route: typing.Optional[str]
    ) -> int:
        query = sqlalchemy.select(projection_versions.c.version).where(
            projection_versions.c.projection == projection,
            projection_versions.c.business_date == business_date,
        )
        if route is None:
            query = query.where(projection_versions.c.route.is_(None))
        else:
            query = query.where(projection_versions.c.route == route)
        latest = await self.database.fetch_val(
            query.order_by(projection_versions.c.version.desc())
        )
        return (latest or 0) + 1

    async def _snapshot(
        self,
        projection: str,
        business_date: str,
        route: typing.Optional[str],
        version: int,
        total_quantity: int,
        event_count: int,
        reason: str,
        confirm: bool,
    ) -> None:
        await self.database.execute(
            projection_versions.insert(),
            values={
                "projection": projection,
                "business_date": business_date,
                "route": route,
                "version": version,
                "total_quantity": total_quantity,
                "event_count": event_count,
                "reason": reason,
                "confirmed": confirm,
            },
        )

    async def daily(self, business_date: str) -> typing.Optional[typing.Mapping]:
        return await self.database.fetch_one(
            daily_totals.select().where(
                daily_totals.c.business_date == business_date
            )
        )

    async def route(
        self, business_date: str, route: str
    ) -> typing.Optional[typing.Mapping]:
        return await self.database.fetch_one(
            route_totals.select().where(
                route_totals.c.business_date == business_date,
                route_totals.c.route == route,
            )
        )

    async def routes(self, business_date: str) -> typing.List[typing.Mapping]:
        return await self.database.fetch_all(
            route_totals.select()
            .where(route_totals.c.business_date == business_date)
            .order_by(route_totals.c.route)
        )

    async def history(
        self, projection: str, business_date: str, route: typing.Optional[str] = None
    ) -> typing.List[typing.Mapping]:
        """All published versions, for the before/after/withdrawal report."""
        query = (
            projection_versions.select()
            .where(
                projection_versions.c.projection == projection,
                projection_versions.c.business_date == business_date,
            )
            .order_by(projection_versions.c.id)
        )
        if route is None:
            query = query.where(projection_versions.c.route.is_(None))
        else:
            query = query.where(projection_versions.c.route == route)
        return await self.database.fetch_all(query)

    async def confirm_pending(self, business_date: str) -> None:
        """
        Recovery path. An unconfirmed product means its publication did not
        finish while the other product was already committed. Only the
        unconfirmed product is rebuilt and confirmed from the folded ledger;
        the confirmed product is untouched, so each product ends with exactly
        one valid update. The superseded unconfirmed snapshots remain in
        history flagged ``confirmed = 0``.
        """
        pending_routes = await self.database.fetch_all(
            route_totals.select().where(
                route_totals.c.business_date == business_date,
                route_totals.c.confirmed.is_(False),
            )
        )
        pending_daily = await self.database.fetch_one(
            daily_totals.select().where(
                daily_totals.c.business_date == business_date,
                daily_totals.c.confirmed.is_(False),
            )
        )
        if not pending_routes and pending_daily is None:
            return

        positions = await self._active_positions(business_date)
        async with self.database.transaction():
            if pending_daily is not None:
                await self._refresh_daily(
                    business_date, positions, "recovery", True
                )
            if pending_routes:
                await self._refresh_route(
                    business_date, positions, "recovery", True
                )

    async def verify_consistency(
        self, business_date: str
    ) -> typing.Dict[str, typing.Any]:
        """
        Cross-check the two current products against the folded ledger state.
        Returns the reconciled totals and whether everything is confirmed.
        """
        positions = [
            position
            for position in await self.ledger.positions(business_date)
            if position["status"] == "active"
        ]
        expected_quantity = sum(position["quantity"] for position in positions)
        expected_events = len(positions)

        daily_row = await self.daily(business_date)
        route_rows = await self.routes(business_date)
        route_quantity = sum(row["total_quantity"] for row in route_rows)
        route_events = sum(row["event_count"] for row in route_rows)

        consistent = (
            daily_row is not None
            and daily_row["total_quantity"] == expected_quantity
            and daily_row["event_count"] == expected_events
            and route_quantity == expected_quantity
            and route_events == expected_events
            and all(row["confirmed"] for row in route_rows)
            and bool(daily_row["confirmed"])
        )
        return {
            "consistent": consistent,
            "expected_quantity": expected_quantity,
            "expected_events": expected_events,
            "daily": daily_row,
            "routes": route_rows,
        }
