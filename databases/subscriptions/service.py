import itertools
import typing

from sqlalchemy.schema import CreateTable, DropTable

from databases import Database
from databases.subscriptions.ledger import OrderLedger
from databases.subscriptions.products import SubscriptionProducts
from databases.subscriptions.schema import metadata


class SubscriptionService:
    """
    Thin facade wiring the event ledger to the two subscription products.

    Event ids are generated per service instance so re-driving the same
    business action is idempotent: callers may append the same event id
    again on retry and it is ignored instead of counted twice.
    """

    def __init__(self, database: Database) -> None:
        self.database = database
        self.ledger = OrderLedger(database)
        self.products = SubscriptionProducts(database, self.ledger)
        self._counter = itertools.count(1)

    async def create_all(self) -> None:
        for table in reversed(metadata.sorted_tables):
            await self.database.execute(DropTable(table, if_exists=True))
        for table in metadata.sorted_tables:
            await self.database.execute(CreateTable(table))

    def _event_id(self, business_date: str, order_ref: str, op: str) -> str:
        return f"{business_date}:{order_ref}:{op}:{next(self._counter)}"

    async def place(
        self, business_date: str, order_ref: str, route: str, quantity: int
    ) -> str:
        event_id = self._event_id(business_date, order_ref, "place")
        await self.ledger.append(
            event_id, business_date, order_ref, "place", route, quantity
        )
        return event_id

    async def change(
        self,
        business_date: str,
        order_ref: str,
        route: str,
        quantity: int,
        event_id: typing.Optional[str] = None,
    ) -> str:
        event_id = event_id or self._event_id(business_date, order_ref, "change")
        await self.ledger.append(
            event_id, business_date, order_ref, "change", route, quantity
        )
        return event_id

    async def withdraw(
        self, business_date: str, order_ref: str, event_id: typing.Optional[str] = None
    ) -> str:
        event_id = event_id or self._event_id(business_date, order_ref, "withdraw")
        await self.ledger.append(event_id, business_date, order_ref, "withdraw")
        return event_id

    async def refresh(
        self, business_date: str, *, reason: str = "refresh", confirm: bool = True
    ) -> typing.Dict[str, int]:
        return await self.products.refresh(
            business_date, reason=reason, confirm=confirm
        )

    async def recover(self, business_date: str) -> None:
        await self.products.confirm_pending(business_date)

    async def verify(self, business_date: str) -> typing.Dict[str, typing.Any]:
        return await self.products.verify_consistency(business_date)
