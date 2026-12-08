"""Shared fixtures for the reconciliation scenario tests."""

from __future__ import annotations

import pytest

from reconcile.authz import READ_ONLY, WRITE, AuthorizationRegistry
from reconcile.ledger import InMemoryLedger
from reconcile.rules import (
    GroupBalanceCap,
    RuleBook,
    TotalBalanceCap,
    UniqueLineNumbers,
)
from reconcile.scenario import board_from_order, build_order, correction_from_order
from reconcile.service import ReconciliationService

SECRET = b"local-test-secret"
ORDER_ID = "ord-1"
VISIBLE = frozenset({0, 2, 4})
BALANCES = [100, 200, 50, 300, 150, 80]
LIMIT = 1_000


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def authz(clock: FakeClock) -> AuthorizationRegistry:
    return AuthorizationRegistry(SECRET, clock=clock)


@pytest.fixture
def rulebook() -> RuleBook:
    return RuleBook(
        [
            TotalBalanceCap(),
            UniqueLineNumbers(),
            GroupBalanceCap(group_prefix="item-00000", cap=500),
        ]
    )


@pytest.fixture
def ledger():
    store = InMemoryLedger()
    store.seed(build_order(ORDER_ID, BALANCES, LIMIT))
    return store


@pytest.fixture
def service(ledger, rulebook, authz, clock: FakeClock) -> ReconciliationService:
    return ReconciliationService(ledger, rulebook, authz, clock=clock)


@pytest.fixture
def write_token(authz: AuthorizationRegistry) -> str:
    return authz.issue("grant-write", ORDER_ID, WRITE, ttl_seconds=60)


@pytest.fixture
def read_token(authz: AuthorizationRegistry) -> str:
    return authz.issue("grant-read", ORDER_ID, READ_ONLY, ttl_seconds=60)


@pytest.fixture
def images(ledger):
    order = ledger.read(ORDER_ID)
    board = board_from_order(order, VISIBLE)
    correction = correction_from_order(
        order,
        VISIBLE,
        {"item-00000": 120},
        correction_id="corr-1",
    )
    return board, correction
