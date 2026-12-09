from types import MappingProxyType
from typing import Dict, cast
import unittest

from prometheus_client.reconciliation import (
    BorrowLedger,
    CapacityPiece,
    ObservationLog,
    PieceStatus,
    Reconciliation,
    RosterEntry,
    Ticket,
    hm,
)


STATION = "spare-1"
SHIFT = "day"


def build_scenario():
    """Roster and real tickets for the overlapping 8-11 shift scenario."""
    roster = [
        RosterEntry(STATION, "line-a", hm(8), hm(10), SHIFT),
        RosterEntry(STATION, "line-b", hm(9), hm(11), SHIFT),
    ]
    ledger = BorrowLedger()
    ticket_a = ledger.register(
        Ticket("A", STATION, "line-a", hm(8), hm(10), shift=SHIFT)
    )
    ticket_b = ledger.register(
        Ticket("B", STATION, "line-b", hm(9), hm(11), shift=SHIFT)
    )
    pieces = [
        CapacityPiece(STATION, hm(9, 5), shift=SHIFT, id="p1"),
        CapacityPiece(STATION, hm(9, 5), shift=SHIFT, id="p2"),
        CapacityPiece(STATION, hm(10, 15), shift=SHIFT, id="p3"),
    ]
    observations = ObservationLog()
    observations.record(STATION, hm(8), True, 0)
    observations.record(STATION, hm(9), True, 2)
    observations.record(STATION, hm(10), True, 4)
    observations.record(STATION, hm(11), True, 6)
    return ledger, roster, ticket_a, ticket_b, pieces, observations


class TestTimeHelper(unittest.TestCase):
    def test_hm_converts_clock_to_minutes(self):
        self.assertEqual(hm(9, 5), 545)
        self.assertEqual(hm(10, 15), 615)


class TestOverlapAttribution(unittest.TestCase):
    def test_overlapping_tickets_leave_pieces_pending(self):
        ledger, roster, _, _, pieces, observations = build_scenario()
        reconciliation = Reconciliation(
            ledger.current_view, pieces, observations, roster
        )
        by_id = {item.piece.id: item for item in reconciliation.attributions()}

        self.assertEqual(by_id["p1"].status, PieceStatus.PENDING)
        self.assertEqual(by_id["p2"].status, PieceStatus.PENDING)
        self.assertIsNone(by_id["p1"].owner)
        self.assertEqual(
            by_id["p1"].candidate_lines, ("line-a", "line-b")
        )
        self.assertTrue(by_id["p1"].observed)

        self.assertEqual(by_id["p3"].status, PieceStatus.EFFECTIVE)
        self.assertEqual(by_id["p3"].owner, "line-b")

    def test_early_return_correction_reattributes_pending_to_b(self):
        ledger, roster, ticket_a, _, pieces, observations = build_scenario()
        before = Reconciliation(
            ledger.current_view, pieces, observations, roster
        )
        self.assertEqual(
            sum(
                1
                for item in before.attributions()
                if item.status == PieceStatus.PENDING
            ),
            2,
        )

        ledger.amend(ticket_a.id, "A2", return_at=hm(9))
        corrected = Reconciliation(
            ledger.current_view, pieces, observations, roster
        )
        by_id = {
            item.piece.id: item for item in corrected.attributions()
        }
        for piece_id in ("p1", "p2", "p3"):
            self.assertEqual(
                by_id[piece_id].status, PieceStatus.EFFECTIVE
            )
            self.assertEqual(by_id[piece_id].owner, "line-b")
        self.assertEqual(
            corrected.effective_by_line()[(STATION, "line-b")], 3
        )

    def test_windows_are_end_exclusive(self):
        ticket = Ticket("T", "s", "line", hm(8), hm(10))
        self.assertTrue(ticket.covers(hm(9, 59)))
        self.assertFalse(ticket.covers(hm(10)))

    def test_return_receipt_shrinks_effective_window(self):
        ticket = Ticket(
            "T", "s", "line", hm(8), hm(10), return_at=hm(9)
        )
        self.assertTrue(ticket.covers(hm(8, 59)))
        self.assertFalse(ticket.covers(hm(9)))


class TestLedgerIntegrity(unittest.TestCase):
    def test_duplicate_submissions_do_not_grow_ledger(self):
        ledger = BorrowLedger()
        ticket = Ticket("A", STATION, "line-a", hm(8), hm(10))
        first = ledger.register(ticket)
        version_after_first = ledger.version
        second = ledger.register(
            Ticket("A", STATION, "line-a", hm(8), hm(10))
        )

        self.assertIs(first, second)
        self.assertEqual(ledger.version, version_after_first)
        self.assertEqual(ledger.total_new_tickets(), 1)

    def test_amend_supersedes_without_double_counting(self):
        ledger = BorrowLedger()
        ledger.register(Ticket("A", STATION, "line-a", hm(8), hm(10)))
        ledger.register(Ticket("B", STATION, "line-b", hm(9), hm(11)))
        ledger.amend("A", "A2", return_at=hm(9))

        self.assertEqual(ledger.total_new_tickets(), 3)
        active = ledger.current_view.tickets
        self.assertNotIn("A", active)
        self.assertIn("A2", active)
        self.assertIn("B", active)
        self.assertEqual(active["A2"].supersedes, "A")

    def test_repeated_return_receipt_is_idempotent(self):
        ledger = BorrowLedger()
        ledger.register(Ticket("A", STATION, "line-a", hm(8), hm(10)))
        version = ledger.version
        ledger.return_ticket("A", hm(9))
        ledger.return_ticket("A", hm(9, 30))
        self.assertEqual(ledger.get("A").return_at, hm(9))
        self.assertEqual(ledger.version, version + 1)

    def test_unapproved_and_cancelled_tickets_are_not_valid_borrows(self):
        ledger = BorrowLedger()
        ledger.register(
            Ticket("D", STATION, "line-d", hm(8), hm(12), approved=False)
        )
        cancelled = ledger.register(
            Ticket("E", STATION, "line-e", hm(8), hm(12))
        )
        ledger.cancel(cancelled.id)
        self.assertEqual(ledger.current_view.active_for(STATION), ())


class TestObservations(unittest.TestCase):
    def test_busy_gauge_confirms_work(self):
        log = ObservationLog()
        log.record("s", hm(9), True, 1)
        self.assertIs(log.coverage("s", hm(9, 30)), True)

    def test_counter_increase_alone_confirms_work(self):
        log = ObservationLog()
        log.record("s", hm(8), False, 0)
        log.record("s", hm(9), False, 3)
        self.assertIs(log.coverage("s", hm(9, 30)), True)

    def test_flat_idle_scrape_reports_idle(self):
        log = ObservationLog()
        log.record("s", hm(8), False, 0)
        log.record("s", hm(9), False, 0)
        self.assertIs(log.coverage("s", hm(8, 30)), False)

    def test_collection_gap_is_unobserved_not_idle(self):
        log = ObservationLog()
        log.record("s", hm(8), True, 0)
        log.record("s", hm(9), True, 2)
        log.mark_gap("s", hm(10))
        self.assertIsNone(log.coverage("s", hm(10, 30)))
        self.assertIsNone(log.coverage("s", hm(7, 30)))
        self.assertIsNone(log.coverage("never-scraped", hm(8, 30)))

    def test_last_scrape_covers_until_the_next_expected_scrape(self):
        log = ObservationLog()
        log.record("s", hm(8), True, 0)
        log.record("s", hm(9), True, 2)
        self.assertIs(log.coverage("s", hm(9, 30)), True)

    def test_bounded_gap_window_resumes_observability(self):
        log = ObservationLog()
        log.record("s", hm(8), False, 0)
        log.mark_gap("s", hm(8, 30), hm(9))
        log.record("s", hm(9), False, 0)
        self.assertIsNone(log.coverage("s", hm(8, 45)))
        self.assertIs(log.coverage("s", hm(9, 30)), False)


class TestPieceStates(unittest.TestCase):
    def test_roster_without_ticket_is_only_planned(self):
        ledger = BorrowLedger()
        roster = [
            RosterEntry("spare-2", "line-c", hm(8), hm(12), SHIFT)
        ]
        observations = ObservationLog()
        observations.record("spare-2", hm(9), True, 1)
        piece = CapacityPiece("spare-2", hm(9), shift=SHIFT)
        reconciliation = Reconciliation(
            ledger.current_view, [piece], observations, roster
        )
        attribution = reconciliation.attributions()[0]
        self.assertEqual(attribution.status, PieceStatus.PLANNED)
        self.assertEqual(attribution.candidate_lines, ("line-c",))
        self.assertTrue(attribution.observed)

    def test_valid_ticket_without_observation_is_unobserved(self):
        ledger = BorrowLedger()
        ledger.register(
            Ticket("C", "spare-2", "line-c", hm(8), hm(12), shift=SHIFT)
        )
        piece = CapacityPiece("spare-2", hm(9), shift=SHIFT)
        reconciliation = Reconciliation(
            ledger.current_view, [piece], ObservationLog()
        )
        attribution = reconciliation.attributions()[0]
        self.assertEqual(attribution.status, PieceStatus.UNOBSERVED)
        self.assertEqual(attribution.owner, "line-c")
        self.assertIsNone(attribution.observed)

    def test_overlap_without_observation_stays_pending(self):
        ledger = BorrowLedger()
        ledger.register(
            Ticket("A", "spare-3", "line-a", hm(8), hm(11), shift=SHIFT)
        )
        ledger.register(
            Ticket("B", "spare-3", "line-b", hm(9), hm(12), shift=SHIFT)
        )
        piece = CapacityPiece("spare-3", hm(10), shift=SHIFT)
        reconciliation = Reconciliation(
            ledger.current_view, [piece], ObservationLog()
        )
        attribution = reconciliation.attributions()[0]
        self.assertEqual(attribution.status, PieceStatus.PENDING)
        self.assertIsNone(attribution.observed)

    def test_unknown_station_piece_is_unobserved(self):
        reconciliation = Reconciliation(
            BorrowLedger().current_view,
            [CapacityPiece("ghost", hm(9), shift=SHIFT)],
            ObservationLog(),
        )
        self.assertEqual(
            reconciliation.attributions()[0].status,
            PieceStatus.UNOBSERVED,
        )


class TestPivotExportAndDrilldown(unittest.TestCase):
    def setUp(self):
        ledger, roster, _, _, pieces, observations = build_scenario()
        self.ledger = ledger
        self.reconciliation = Reconciliation(
            ledger.current_view, pieces, observations, roster
        )

    def test_pivot_separates_the_four_states(self):
        pivot = self.reconciliation.pivot()
        bucket = pivot[STATION]
        self.assertEqual(bucket[PieceStatus.PENDING]["pieces"], 2)
        self.assertEqual(bucket[PieceStatus.EFFECTIVE]["pieces"], 1)
        self.assertEqual(bucket[PieceStatus.PLANNED]["pieces"], 0)
        self.assertEqual(bucket[PieceStatus.UNOBSERVED]["pieces"], 0)

    def test_export_uses_same_data_as_pivot(self):
        pivot = self.reconciliation.pivot()
        rows = self.reconciliation.export_rows()
        pivoted_pieces = sum(
            cell["pieces"]
            for bucket in pivot.values()
            for cell in bucket.values()
        )
        self.assertEqual(pivoted_pieces, len(rows))
        self.assertEqual(
            sum(1 for row in rows if row["status"] == "pending"), 2
        )

    def test_csv_export_has_header_and_rows(self):
        csv_text = self.reconciliation.export_csv()
        lines = csv_text.strip().splitlines()
        self.assertTrue(lines[0].startswith("version,station,shift,at"))
        self.assertEqual(len(lines), 4)

    def test_drilldown_is_scoped_to_one_station(self):
        other = CapacityPiece("spare-9", hm(9), shift=SHIFT)
        existing_pieces = [
            attribution.piece
            for attribution in self.reconciliation.attributions()
        ]
        reconciliation = Reconciliation(
            self.ledger.current_view,
            existing_pieces + [other],
            ObservationLog(),
        )
        self.assertEqual(len(reconciliation.drilldown(STATION)), 3)
        self.assertEqual(len(reconciliation.drilldown("spare-9")), 1)
        self.assertEqual(
            len(reconciliation.drilldown(STATION, SHIFT)), 3
        )


class TestVersionedViews(unittest.TestCase):
    def test_other_station_update_keeps_prior_view_queryable(self):
        ledger, roster, _, _, pieces, observations = build_scenario()
        old_view = ledger.current_view
        old_report = Reconciliation(
            old_view, pieces, observations, roster
        )
        old_pending = sum(
            1
            for item in old_report.attributions()
            if item.status == PieceStatus.PENDING
        )

        ledger.register(
            Ticket("Z", "spare-9", "line-z", hm(8), hm(12))
        )
        ledger.amend("A", "A2", return_at=hm(9))

        self.assertEqual(len(old_view.active_for(STATION)), 2)
        self.assertEqual(
            len(ledger.current_view.active_for("spare-9")), 1
        )
        frozen = Reconciliation(
            old_view, pieces, observations, roster
        )
        self.assertEqual(
            sum(
                1
                for item in frozen.attributions()
                if item.status == PieceStatus.PENDING
            ),
            old_pending,
        )
        self.assertEqual(ledger.view(1).version, 1)

    def test_each_view_is_immutable(self):
        ledger = BorrowLedger()
        ledger.register(Ticket("A", STATION, "line-a", hm(8), hm(10)))
        view = ledger.current_view
        self.assertIsInstance(view.tickets, MappingProxyType)
        self.assertIsInstance(view.by_station, MappingProxyType)
        with self.assertRaises(TypeError):
            cast(Dict[str, Ticket], view.tickets)["B"] = Ticket(
                "B", STATION, "line-b", hm(9), hm(11)
            )


class TestDailyReport(unittest.TestCase):
    def test_stopped_collection_shows_unobserved_not_idle(self):
        ledger = BorrowLedger()
        ledger.register(
            Ticket("B", STATION, "line-b", hm(9), hm(11), shift=SHIFT)
        )
        observations = ObservationLog()
        observations.record(STATION, hm(8), False, 0)
        observations.record(STATION, hm(9), False, 0)
        observations.mark_gap(STATION, hm(10))
        reconciliation = Reconciliation(
            ledger.current_view, [], observations
        )
        report = reconciliation.daily_report(
            STATION, [hm(8, 30), hm(10, 30)]
        )
        self.assertEqual(report[0]["state"], "idle")
        self.assertEqual(report[1]["state"], "unobserved")
        self.assertEqual(report[1]["owner"], "line-b")

    def test_contested_slot_is_flagged(self):
        ledger = BorrowLedger()
        ledger.register(
            Ticket("A", STATION, "line-a", hm(8), hm(10), shift=SHIFT)
        )
        ledger.register(
            Ticket("B", STATION, "line-b", hm(9), hm(11), shift=SHIFT)
        )
        reconciliation = Reconciliation(
            ledger.current_view, [], ObservationLog()
        )
        report = reconciliation.daily_report(
            STATION, [hm(9, 30), hm(10, 30)]
        )
        self.assertTrue(report[0]["contested"])
        self.assertIsNone(report[0]["owner"])
        self.assertFalse(report[1]["contested"])
        self.assertEqual(report[1]["owner"], "line-b")


if __name__ == "__main__":
    unittest.main()
