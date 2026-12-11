"""Acceptance tests for the two-team staging/ledger allocation flow."""

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from staging_allocation import (
    RosterShortfallError,
    StaleAvailabilityError,
    TeamSession,
    correct_ledger,
    init_store,
)

TEAM_A_ROSTER = [f"a-contact-{i}" for i in range(1, 8)]
TEAM_B_ROSTER = [f"b-contact-{i}" for i in range(1, 7)]
A_ONLY_CONTACT = "a-contact-1"


class AllocationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        td = TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.db_path = Path(td.name) / "ledger.db"

    async def open_teams(self):
        team_a = await TeamSession(self.db_path, "A").open(TEAM_A_ROSTER)
        team_b = await TeamSession(self.db_path, "B").open(TEAM_B_ROSTER)
        self.addAsyncCleanup(team_a.close)
        self.addAsyncCleanup(team_b.close)
        return team_a, team_b

    async def test_shift_switch_scenario(self):
        await init_store(self.db_path, "X", 10)
        team_a, team_b = await self.open_teams()

        # Each connection stages only its own roster under the same name.
        self.assertEqual(await team_a.staging_names(), TEAM_A_ROSTER)
        self.assertEqual(await team_b.staging_names(), TEAM_B_ROSTER)

        # Team A confirms 6 of X against the original total of 10.
        receipt_a = await team_a.confirm("A-1", "X", 6)
        self.assertEqual(receipt_a.quantity, 6)
        self.assertTrue(set(receipt_a.contacts) <= set(TEAM_A_ROSTER))

        # Team B still holds the pre-switch balance (10 - 6 = 4).
        stale_view = await team_b.read_available("X")
        self.assertEqual(stale_view, 4)

        # Shift switch corrects the official ledger to 8.
        await correct_ledger(self.db_path, "X", 8)

        # B's stale request for 4 is rejected with the real allocatable count.
        with self.assertRaises(StaleAvailabilityError) as ctx:
            await team_b.confirm("B-1", "X", stale_view)
        self.assertEqual(ctx.exception.available, 2)

        # B retries with the corrected count: 2 confirmed, 2 left pending.
        receipt_b = await team_b.confirm("B-1", "X", ctx.exception.available)
        self.assertEqual(receipt_b.quantity, 2)
        pending_b = stale_view - receipt_b.quantity
        self.assertEqual(pending_b, 2)

        # B's recipients come only from B's own roster, never A-only rows.
        self.assertTrue(set(receipt_b.contacts) <= set(TEAM_B_ROSTER))
        self.assertNotIn(A_ONLY_CONTACT, receipt_b.contacts)
        self.assertTrue(set(receipt_b.contacts).isdisjoint(receipt_a.contacts))

        # Both connections read back the same official state: 8 of 8 confirmed.
        for session in (team_a, team_b):
            self.assertEqual(await session.read_available("X"), 0)
            self.assertEqual(
                await session.confirmed_contacts("A"), list(receipt_a.contacts)
            )
            self.assertEqual(
                await session.confirmed_contacts("B"), list(receipt_b.contacts)
            )

        # A's original roster receipt is still queryable after the correction.
        self.assertEqual(receipt_a.quantity, 6)

        # Reopen both connections: A's confirmation persists and replays
        # without reallocating; the ledger stays at 8 confirmed.
        await team_a.close()
        await team_b.close()
        team_a, team_b = await self.open_teams()
        replay = await team_a.confirm("A-1", "X", 6)
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.contacts, receipt_a.contacts)
        self.assertEqual(await team_a.read_available("X"), 0)
        self.assertEqual(await team_b.read_available("X"), 0)

    async def test_failure_receipts_distinguish_causes(self):
        await init_store(self.db_path, "X", 8)
        team_a, team_b = await self.open_teams()
        await team_a.confirm("A-1", "X", 6)

        # Asking for more than the ledger has left -> stale availability.
        with self.assertRaises(StaleAvailabilityError) as stale:
            await team_b.confirm("B-1", "X", 4)
        self.assertEqual(stale.exception.available, 2)

        # Asking for more than B's own roster holds -> roster shortfall,
        # even though the request also exceeds the ledger balance.
        with self.assertRaises(RosterShortfallError) as shortfall:
            await team_b.confirm("B-2", "X", len(TEAM_B_ROSTER) + 1)
        self.assertEqual(shortfall.exception.present, len(TEAM_B_ROSTER))

        # Nothing was confirmed by the failed attempts.
        self.assertEqual(await team_b.confirmed_contacts("B"), [])
        self.assertEqual(await team_b.read_available("X"), 2)

    async def test_concurrent_submission_never_overbooks(self):
        await init_store(self.db_path, "X", 8)
        team_a, team_b = await self.open_teams()

        results = await asyncio.gather(
            team_a.confirm("A-1", "X", 6),
            team_b.confirm("B-1", "X", 4),
            return_exceptions=True,
        )
        receipts = [r for r in results if not isinstance(r, Exception)]
        errors = [r for r in results if isinstance(r, Exception)]

        # 6 + 4 > 8, so exactly one request is rejected as stale.
        self.assertEqual(len(receipts), 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], StaleAvailabilityError)

        # The rejected team retries with the real allocatable count.
        loser = team_b if isinstance(results[1], Exception) else team_a
        retry = await loser.confirm(
            "B-1" if loser is team_b else "A-1", "X", errors[0].available
        )
        receipts.append(retry)

        confirmed_total = sum(r.quantity for r in receipts)
        self.assertEqual(confirmed_total, 8)
        self.assertLessEqual(confirmed_total, 8)
        self.assertEqual(await team_a.read_available("X"), 0)
        self.assertEqual(await team_b.read_available("X"), 0)

        # Retrying an already-confirmed request replays without reallocating.
        again = await team_b.confirm("B-1", "X", 2)
        self.assertTrue(again.replayed)
        self.assertEqual(await team_b.read_available("X"), 0)

        # B never picks up rows from A's roster, even under concurrency.
        confirmed_b = await team_b.confirmed_contacts("B")
        self.assertTrue(set(confirmed_b) <= set(TEAM_B_ROSTER))
        self.assertNotIn(A_ONLY_CONTACT, confirmed_b)


if __name__ == "__main__":
    unittest.main()
