import typing

import sqlalchemy

from databases import Database
from databases.subscriptions.schema import order_events, order_positions


class OrderLedger:
    """
    Append-only order event ledger.

    The ledger is the single source of truth. Projections are rebuilt from
    it, so a re-delivery can never double-count: duplicate event ids are
    rejected, and every read is derived from the folded state.
    """

    def __init__(self, database: Database) -> None:
        self.database = database

    async def append(
        self,
        event_id: str,
        business_date: str,
        order_ref: str,
        op: str,
        route: typing.Optional[str] = None,
        quantity: typing.Optional[int] = None,
    ) -> bool:
        """
        Append an event. Returns ``True`` when appended, ``False`` when the
        event id was already present (idempotent re-delivery).
        """
        existing = await self.database.fetch_val(
            sqlalchemy.select(order_events.c.event_id).where(
                order_events.c.event_id == event_id
            )
        )
        if existing is not None:
            return False
        await self.database.execute(
            order_events.insert(),
            values={
                "event_id": event_id,
                "business_date": business_date,
                "order_ref": order_ref,
                "op": op,
                "route": route,
                "quantity": quantity,
            },
        )
        return True

    async def events(self, business_date: str) -> typing.List[typing.Mapping]:
        query = (
            order_events.select()
            .where(order_events.c.business_date == business_date)
            .order_by(order_events.c.seq)
        )
        return await self.database.fetch_all(query)

    async def refresh_positions(self, business_date: str) -> None:
        """
        Fold the event log for one business date into ``order_positions``.

        Folding is a full replacement per date, so stale routes (the old
        east-line row for a changed order) are removed rather than left
        behind, and re-running the refresh cannot accumulate twice.
        """
        events = await self.events(business_date)
        await self.database.execute(
            order_positions.delete().where(
                order_positions.c.business_date == business_date
            )
        )

        states: typing.Dict[str, typing.Dict[str, typing.Any]] = {}
        for event in events:
            state = states.setdefault(
                event["order_ref"],
                {
                    "business_date": business_date,
                    "order_ref": event["order_ref"],
                    "original_route": event["route"],
                    "original_quantity": event["quantity"],
                    "current_route": event["route"],
                    "quantity": event["quantity"],
                    "status": "active",
                },
            )
            if event["op"] == "change":
                state["current_route"] = event["route"]
                state["quantity"] = event["quantity"]
            elif event["op"] == "withdraw":
                state["status"] = "withdrawn"

        for state in states.values():
            await self.database.execute(order_positions.insert(), values=state)

    async def positions(self, business_date: str) -> typing.List[typing.Mapping]:
        query = order_positions.select().where(
            order_positions.c.business_date == business_date
        )
        return await self.database.fetch_all(query)

    async def original_route_view(
        self, business_date: str, route: str
    ) -> typing.List[typing.Mapping]:
        """
        Legacy ``(date, route, original order ref, quantity)`` view.

        Orders are located by the route of their *first valid event*, so
        order E (4 items, originally east) stays queryable on the east line
        after it has been changed to the west line.
        """
        query = (
            sqlalchemy.select(
                order_positions.c.business_date.label("business_date"),
                order_positions.c.original_route.label("route"),
                order_positions.c.order_ref.label("order_ref"),
                order_positions.c.original_quantity.label("quantity"),
            )
            .where(
                order_positions.c.business_date == business_date,
                order_positions.c.original_route == route,
                order_positions.c.status == "active",
            )
            .order_by(order_positions.c.order_ref)
        )
        return await self.database.fetch_all(query)
