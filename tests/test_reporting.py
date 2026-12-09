import unittest
from datetime import datetime, timedelta, timezone

from prometheus_client.reporting import (
    DailyReporter, EvidenceLedger, ExporterSample, Interval, ProcessGeneration,
    ReportPolicy, ReportReceipt, ReportState, ScrapeTicket, TicketAction,
)


def at(hour, minute=0):
    return datetime(2026, 12, 10, hour, minute, tzinfo=timezone.utc)


def ticket(ticket_id, site, action, effective, received=None, source="ops", label="K"):
    return ScrapeTicket(
        ticket_id=ticket_id,
        site_id=site,
        action=action,
        effective_at=effective,
        received_at=received or effective,
        source=source,
        label=label,
    )


def receipt(receipt_id, site, start, end, received, value=0.0, label="K", valid=True):
    return ReportReceipt(
        receipt_id=receipt_id,
        site_id=site,
        valid_from=start,
        valid_to=end,
        received_at=received,
        value=value,
        source="device",
        label=label,
        valid=valid,
    )


def sample(sample_id, site, timestamp, value=0.0, generation=None):
    return ExporterSample(
        sample_id=sample_id,
        site_id=site,
        label="K",
        value=value,
        timestamp=timestamp,
        source="exporter",
        generation=generation,
    )


class TestDailyReporting(unittest.TestCase):
    def setUp(self):
        self.ledger = EvidenceLedger()
        self.reporter = DailyReporter(self.ledger, ReportPolicy())

    def resolve(self, site):
        report_id = f"r-{len(self.reporter.versions)}"
        version = self.reporter.issue(report_id, at(10), at(8), at(10))
        return version.entries_for(site)

    def test_true_zero_requires_a_signed_valid_report(self):
        self.ledger.add(ticket("t1", "new", TicketAction.START, at(8)))
        self.ledger.add(sample("s1", "new", at(8, 10)))
        entries = self.resolve("new")
        self.assertEqual([entry.state for entry in entries],
                         [ReportState.MISSING] * 2)
        self.assertEqual(entries[0].observed_value, 0.0)

        self.ledger.add(receipt("rc1", "new", at(9), at(10), at(9, 5)))
        entries = self.resolve("new")
        self.assertEqual(entries[0].state, ReportState.MISSING)
        self.assertEqual(entries[1].state, ReportState.TRUE_ZERO)
        self.assertEqual(entries[1].value, 0.0)

    def test_not_started_differs_from_missing(self):
        self.ledger.add(ticket("t1", "later", TicketAction.START, at(9)))
        entries = self.resolve("later")
        self.assertEqual(entries[0].state, ReportState.NOT_STARTED)
        self.assertEqual(entries[1].state, ReportState.MISSING)

    def test_stopped_station_keeps_old_exporter_value_as_stale(self):
        self.ledger.add(ticket("t1", "old", TicketAction.START, at(1)))
        self.ledger.add(ticket("t2", "old", TicketAction.STOP, at(8)))
        self.ledger.add(sample("s1", "old", at(8, 30)))
        entries = self.resolve("old")
        self.assertEqual({entry.state for entry in entries}, {ReportState.STALE})
        self.assertEqual(entries[0].observed_value, 0.0)

    def test_stop_on_boundary_does_not_promote_old_receipt(self):
        self.ledger.add(ticket("t1", "boundary", TicketAction.START, at(7)))
        self.ledger.add(ticket("t2", "boundary", TicketAction.STOP, at(8)))
        self.ledger.add(receipt("old", "boundary", at(7), at(8), at(7, 55)))
        entries = self.resolve("boundary")
        self.assertEqual(entries[0].state, ReportState.STALE)
        self.assertIsNone(entries[0].value)

    def test_late_receipt_does_not_change_issued_version(self):
        self.ledger.add(ticket("t1", "new", TicketAction.START, at(8)))
        issued = self.reporter.issue("issued", at(8, 30), at(8), at(10))
        self.ledger.add(receipt("late", "new", at(9), at(10), at(9, 5)))
        supplement = self.reporter.supplement("supplement", "issued", at(10))
        self.assertEqual(issued.entries_for("new")[0].state, ReportState.MISSING)
        self.assertEqual(supplement.entries_for("new")[0].state, ReportState.MISSING)
        self.assertEqual(supplement.entries_for("new")[1].state, ReportState.TRUE_ZERO)
        self.assertEqual(
            {key.interval.start for key in supplement.recomputed_keys},
            {at(9)},
        )
        self.assertEqual(supplement.late_evidence, ("late",))

    def test_reused_label_keeps_site_identity(self):
        self.ledger.add(ticket("a1", "site-a", TicketAction.START, at(8)))
        self.ledger.add(ticket("b1", "site-b", TicketAction.START, at(8)))
        self.ledger.add(receipt("a-rc", "site-a", at(8), at(9), at(8, 5)))
        self.ledger.add(receipt("b-rc", "site-b", at(8), at(9), at(8, 5), value=5))
        version = self.reporter.issue("r", at(10), at(8), at(10))
        a = version.entry("site-a", "K", Interval(at(8), at(9)))
        b = version.entry("site-b", "K", Interval(at(8), at(9)))
        self.assertEqual((a.label, a.site_id, a.value), ("K", "site-a", 0.0))
        self.assertEqual((b.label, b.site_id, b.value), ("K", "site-b", 5.0))

    def test_conflicting_ticket_sources_stay_pending(self):
        self.ledger.add(ticket("start", "x", TicketAction.START, at(8), source="ops"))
        self.ledger.add(ticket("stop", "x", TicketAction.STOP, at(8), source="vendor"))
        version = self.reporter.issue("r", at(10), at(8), at(10))
        entry = version.entries_for("x")[0]
        self.assertEqual(entry.state, ReportState.PENDING_REVIEW)
        self.assertEqual(len(entry.conflicts), 1)
        self.assertEqual(
            {claim.source for claim in entry.conflicts[0].claims},
            {"ops", "vendor"},
        )

    def test_late_evidence_for_one_site_leaves_others_untouched(self):
        self.ledger.add(ticket("a", "site-a", TicketAction.START, at(8)))
        self.ledger.add(ticket("b", "site-b", TicketAction.START, at(8)))
        issued = self.reporter.issue("issued", at(8, 30), at(8), at(10))
        self.ledger.add(ticket("b-late", "site-b", TicketAction.STOP, at(9), at(9)))
        supplement = self.reporter.supplement("supplement", "issued", at(10))
        self.assertFalse(
            any(key.site_id == "site-a" for key in supplement.recomputed_keys)
        )
        self.assertEqual(
            issued.entry("site-a", "K", Interval(at(8), at(9))),
            supplement.entry("site-a", "K", Interval(at(8), at(9))),
        )

    def test_receipt_coverage_and_adopted_evidence_are_auditable(self):
        self.ledger.add(ticket("t1", "full", TicketAction.START, at(8)))
        self.ledger.add(receipt("rc", "full", at(8, 15), at(9), at(8, 20)))
        entries = self.resolve("full")
        self.assertEqual(entries[0].value, 0.0)
        self.assertEqual(entries[0].coverage, Interval(at(8, 15), at(9)))
        self.assertEqual(entries[0].gaps, (Interval(at(8), at(8, 15)),))
        self.assertEqual(entries[0].adopted_evidence, ("rc",))

    def test_sample_from_dead_generation_is_stale(self):
        self.ledger.add(ticket("t1", "g", TicketAction.START, at(8)))
        self.ledger.add(ProcessGeneration("gen-1", "g", "1", at(7), "agent", ended_at=at(8, 30)))
        self.ledger.add(sample("s1", "g", at(8, 45), generation="1"))
        entries = self.resolve("g")
        self.assertEqual(entries[0].state, ReportState.STALE)

    def test_history_and_daily_chart_are_per_version(self):
        self.ledger.add(ticket("t1", "h", TicketAction.START, at(8)))
        self.reporter.issue("v1", at(8, 30), at(8), at(10))
        self.ledger.add(receipt("late", "h", at(9), at(10), at(9, 5)))
        self.reporter.supplement("v2", "v1", at(10))
        key = Interval(at(9), at(10))
        self.assertEqual(self.reporter.version("v1").entry("h", "K", key).state,
                         ReportState.MISSING)
        self.assertEqual(self.reporter.version("v2").entry("h", "K", key).state,
                         ReportState.TRUE_ZERO)

    def test_reconciliation_keeps_emitted_values_and_sources(self):
        self.ledger.add(ticket("t1", "audit", TicketAction.START, at(8)))
        self.ledger.add(receipt("rc", "audit", at(8), at(9), at(8, 5)))
        self.reporter.issue("v1", at(10), at(8), at(10))
        payload = self.reporter.reconciliation("v1")
        self.assertEqual(payload["adopted_evidence"], ["rc"])
        first = payload["emitted"][0]
        self.assertEqual(first["tickets"], ["t1"])
        self.assertEqual(payload["coverage"], {
            "report_start": "2026-12-10T08:00:00Z",
            "report_end": "2026-12-10T10:00:00Z",
        })
        emitted = payload["emitted"][0]
        self.assertEqual(emitted["value"], 0.0)
        self.assertEqual(emitted["adopted_evidence"], ["rc"])

    def test_daily_chart_groups_by_interval_across_versions(self):
        self.ledger.add(ticket("t1", "chart", TicketAction.START, at(8)))
        self.reporter.issue("v1", at(8, 30), at(8), at(10))
        self.ledger.add(receipt("late", "chart", at(9), at(10), at(9, 5)))
        self.reporter.supplement("v2", "v1", at(10))
        records = dict(self.reporter.daily_chart("chart"))
        key = next(k for k in records if k.interval.start == at(9))
        self.assertEqual([point.version_id for point in records[key]], ["v1", "v2"])
        self.assertEqual([point.entry.state for point in records[key]],
                         [ReportState.MISSING, ReportState.TRUE_ZERO])

    def test_json_style_evidence_ingestion(self):
        self.ledger.add_dicts([
            {
                "kind": "ticket",
                "ticket_id": "t1",
                "site_id": "json",
                "action": "start",
                "effective_at": "2026-12-10T08:00:00Z",
                "received_at": "2026-12-10T08:01:00Z",
                "source": "ops",
                "label": "K",
            },
            {
                "kind": "receipt",
                "receipt_id": "rc1",
                "site_id": "json",
                "valid_from": "2026-12-10T08:00:00Z",
                "valid_to": "2026-12-10T09:00:00Z",
                "received_at": "2026-12-10T08:05:00Z",
                "value": 0.0,
                "source": "device",
                "label": "K",
            },
        ])
        version = self.reporter.issue("json", at(10), at(8), at(10))
        entry = version.entry("json", "K", Interval(at(8), at(9)))
        self.assertEqual(entry.state, ReportState.TRUE_ZERO)
        self.assertEqual(entry.adopted_evidence, ("rc1",))

    def test_invalid_receipt_is_not_adopted(self):
        self.ledger.add(ticket("t1", "invalid", TicketAction.START, at(8)))
        self.ledger.add(receipt("bad", "invalid", at(8), at(9), at(8, 5), valid=False))
        entry = self.resolve("invalid")[0]
        self.assertEqual(entry.state, ReportState.MISSING)
        self.assertEqual(entry.adopted_evidence, ())

    def test_late_start_ticket_leaves_earlier_interval_not_started(self):
        self.ledger.add(ticket("t1", "late", TicketAction.START, at(9)))
        entries = self.resolve("late")
        self.assertEqual(entries[0].state, ReportState.NOT_STARTED)
        self.assertEqual(entries[1].state, ReportState.MISSING)

    def test_policy_can_require_start_ticket(self):
        reporter = DailyReporter(self.ledger, ReportPolicy(require_start_ticket=True))
        self.ledger.add(receipt("rc", "unticketed", at(8), at(9), at(8, 5)))
        version = reporter.issue("strict", at(10), at(8), at(10))
        self.assertEqual(version.entries_for("unticketed")[0].state,
                         ReportState.NOT_STARTED)

    def test_supplement_without_late_evidence_recomputes_nothing(self):
        self.ledger.add(ticket("t1", "quiet", TicketAction.START, at(8)))
        issued = self.reporter.issue("v1", at(8, 30), at(8), at(10))
        supplement = self.reporter.supplement("v2", "v1", at(10))
        self.assertEqual(supplement.recomputed_keys, ())
        self.assertEqual(dict(issued.entries), dict(supplement.entries))

    def test_duplicate_evidence_is_rejected(self):
        self.ledger.add(ticket("t1", "dup", TicketAction.START, at(8)))
        with self.assertRaisesRegex(ValueError, "duplicate evidence id"):
            self.ledger.add(ticket("t1", "dup", TicketAction.START, at(8)))

    def test_partial_positive_coverage_reports_measured_with_gap(self):
        self.ledger.add(ticket("t1", "partial", TicketAction.START, at(8)))
        self.ledger.add(receipt("rc", "partial", at(8), at(8, 15), at(8, 5), value=3))
        entry = self.resolve("partial")[0]
        self.assertEqual(entry.state, ReportState.MEASURED)
        self.assertEqual(entry.value, 3.0)
        self.assertEqual(entry.gaps, (Interval(at(8, 15), at(9)),))

    def test_supplement_without_reuse_still_reports_scope(self):
        reporter = DailyReporter(self.ledger, ReportPolicy(reuse_unchanged_entries=False))
        self.ledger.add(ticket("t1", "noreuse", TicketAction.START, at(8)))
        reporter.issue("v1", at(8, 30), at(8), at(10))
        supplement = reporter.supplement("v2", "v1", at(10))
        self.assertEqual(len(supplement.entries), 2)
        self.assertEqual(supplement.recomputed_keys, ())


if __name__ == "__main__":
    unittest.main()
