import json
import math
import os
import tempfile
import unittest

from prometheus_client import CollectorRegistry, Histogram, Summary
from prometheus_client import latency_report as lr
from prometheus_client.exposition import generate_latest


def build_registry():
    registry = CollectorRegistry()
    summary = Summary(
        'rpc_latency_attempts',
        'Latency of every processed call attempt',
        ['route'],
        registry=registry,
    )
    histogram = Histogram(
        'rpc_latency_success',
        'Latency of calls with a real success receipt',
        ['route'],
        registry=registry,
    )
    return registry, summary, histogram


class QuantileIntervalTest(unittest.TestCase):
    def test_locates_quantile_inside_buckets(self):
        bounds = (1.0, 2.0, 3.0, math.inf)
        # Cumulative counts: one observation <= 1, a second <= 2.
        growth = (1.0, 2.0, 2.0, 2.0)
        interval = lr.quantile_interval(growth, bounds, 0.95)
        self.assertEqual(interval, lr.QuantileRange(1.0, 2.0))

    def test_open_tail_when_quantile_only_in_inf_bucket(self):
        bounds = (1.0, 2.0, math.inf)
        growth = (0.0, 0.0, 3.0)
        interval = lr.quantile_interval(growth, bounds, 0.95)
        self.assertEqual(interval, lr.QuantileRange(2.0, None))

    def test_no_observations(self):
        self.assertIsNone(
            lr.quantile_interval((0.0, 0.0), (1.0, math.inf), 0.95))


class ScrapeArchiveTest(unittest.TestCase):
    def test_archives_raw_scrapes_and_reopens(self):
        registry, summary, histogram = build_registry()
        with tempfile.TemporaryDirectory() as directory:
            archive = lr.ScrapeArchive(directory)
            summary.labels('/a').observe(0.5)
            archive.record_scrape(registry, captured_at=100.0)
            histogram.labels('/a').observe(0.5)
            archive.record_scrape(registry, captured_at=200.0)

            reopened = lr.reopen_archive(directory)
            self.assertEqual(len(reopened.records()), 2)
            evidence = reopened.evidence({'route': '/a'})
            self.assertEqual(evidence[0].summary.count, 1.0)
            self.assertIsNone(evidence[0].histogram)
            self.assertEqual(evidence[1].histogram.count, 1.0)
            self.assertEqual(evidence[1].summary.count, 1.0)

    def test_in_memory_archive_accepts_raw_text(self):
        registry, summary, histogram = build_registry()
        summary.labels('/a').observe(1.0)
        histogram.labels('/a').observe(1.0)
        text = generate_latest(registry).decode('utf-8')
        archive = lr.ScrapeArchive()
        record = archive.record_scrape(text, captured_at=1.0)
        self.assertTrue(record.scrape_id)
        evidence = archive.evidence({'route': '/a'})
        self.assertEqual(evidence[0].summary.total, 1.0)
        self.assertEqual(evidence[0].histogram.total, 1.0)

    def test_multiple_series_require_label_selector(self):
        registry, summary, histogram = build_registry()
        summary.labels('/a').observe(0.5)
        summary.labels('/b').observe(0.5)
        archive = lr.ScrapeArchive()
        archive.record_scrape(registry, captured_at=1.0)
        with self.assertRaises(ValueError):
            archive.evidence()


class DiagnosticScenarioTest(unittest.TestCase):
    def _archive(self, observations, start=100.0, end=200.0):
        """Record a baseline scrape and one scrape per supplied step."""

        registry, summary, histogram = build_registry()
        archive = lr.ScrapeArchive()
        archive.record_scrape(registry, captured_at=start - 10.0)
        for index, step in enumerate(observations):
            for value in step.get('attempts', ()):
                summary.labels('/a').observe(value)
            for value in step.get('receipts', ()):
                histogram.labels('/a').observe(value)
            archive.record_scrape(
                registry, captured_at=start + 10.0 * (index + 1))
        return archive

    def test_healthy_window_is_inconclusive_but_success_possible(self):
        archive = self._archive([
            {'attempts': (0.5, 1.5), 'receipts': (0.5, 1.5)},
        ])
        diagnostic = lr.build_diagnostic(archive, 100.0, 200.0)
        self.assertEqual(diagnostic.status, lr.EvidenceStatus.INCONCLUSIVE)
        self.assertEqual(diagnostic.proven_attempts, 2.0)
        self.assertEqual(diagnostic.proven_success_receipts, 2.0)
        self.assertEqual(diagnostic.proven_non_success_attempts, 0.0)
        self.assertTrue(
            diagnostic.inconclusive.all_attempts_succeeded_possible)
        self.assertEqual(
            diagnostic.inconclusive.possible_failed_attempts, (0.0, 2.0))
        self.assertIsNotNone(diagnostic.proven_p95)
        self.assertEqual(diagnostic.proven_p95.upper, 2.5)

    def test_slow_failed_call_leaves_summary_only_evidence(self):
        archive = self._archive([
            {'attempts': (0.5, 1.5, 8.0), 'receipts': (0.5, 1.5)},
        ])
        diagnostic = lr.build_diagnostic(archive, 100.0, 200.0)
        self.assertEqual(
            diagnostic.status,
            lr.EvidenceStatus.PROVEN_NON_SUCCESS_ATTEMPTS,
        )
        self.assertEqual(diagnostic.proven_attempts, 3.0)
        self.assertEqual(diagnostic.proven_attempt_seconds, 10.0)
        self.assertEqual(diagnostic.proven_success_receipts, 2.0)
        self.assertEqual(diagnostic.proven_success_seconds, 2.0)
        self.assertEqual(diagnostic.proven_non_success_attempts, 1.0)
        self.assertEqual(
            diagnostic.inconclusive.possible_failed_attempts, (1.0, 3.0))
        # The proven P95 only covers receipts; the all-attempt P95 is open.
        self.assertEqual(diagnostic.proven_p95.upper, 2.5)
        self.assertIsNone(
            diagnostic.inconclusive.plausible_attempt_p95.upper)
        # Every scrape is traceable: summary shows 3 attempts, histogram 2.
        final_scrape = diagnostic.scrapes[-1]
        self.assertEqual(final_scrape.summary.count, 3.0)
        self.assertEqual(final_scrape.histogram.count, 2.0)

    def test_redelivered_receipt_without_new_call(self):
        archive = self._archive([
            {'attempts': (0.5, 1.5),
             'receipts': (0.5, 1.5, 1.5)},
        ])
        diagnostic = lr.build_diagnostic(archive, 100.0, 200.0)
        self.assertEqual(
            diagnostic.status, lr.EvidenceStatus.PROVEN_REDELIVERY)
        self.assertEqual(diagnostic.proven_attempts, 2.0)
        self.assertEqual(diagnostic.proven_success_receipts, 3.0)
        self.assertEqual(
            diagnostic.inconclusive.possible_redelivered_receipts,
            (1.0, 3.0))
        self.assertTrue(
            diagnostic.inconclusive.all_receipts_redelivered_possible)
        final_scrape = diagnostic.scrapes[-1]
        self.assertEqual(final_scrape.summary.count, 2.0)
        self.assertEqual(final_scrape.histogram.count, 3.0)

    def test_same_summary_totals_but_different_evidence_classify_differently(self):
        failure_archive = self._archive([
            {'attempts': (0.5, 1.5, 8.0), 'receipts': (0.5, 1.5)},
        ])
        redelivery_archive = self._archive([
            {'attempts': (0.5, 1.5, 8.0),
             'receipts': (0.5, 1.5, 8.0, 1.5)},
        ])
        failure = lr.build_diagnostic(failure_archive, 100.0, 200.0)
        redelivery = lr.build_diagnostic(
            redelivery_archive, 100.0, 200.0)
        self.assertEqual(
            failure.proven_attempt_seconds,
            redelivery.proven_attempt_seconds,
        )
        self.assertEqual(failure.proven_attempts, redelivery.proven_attempts)
        self.assertNotEqual(failure.status, redelivery.status)
        self.assertEqual(
            failure.status,
            lr.EvidenceStatus.PROVEN_NON_SUCCESS_ATTEMPTS)
        self.assertEqual(
            redelivery.status, lr.EvidenceStatus.PROVEN_REDELIVERY)

    def test_counter_reset_mid_window_is_handled(self):
        archive = lr.ScrapeArchive()
        registry, summary, histogram = build_registry()
        archive.record_scrape(registry, captured_at=90.0)
        for _ in range(3):
            summary.labels('/a').observe(0.5)
            histogram.labels('/a').observe(0.5)
        archive.record_scrape(registry, captured_at=120.0)

        # Process restart: fresh registry, counters begin at zero again.
        registry, summary, histogram = build_registry()
        summary.labels('/a').observe(0.7)
        histogram.labels('/a').observe(0.7)
        archive.record_scrape(registry, captured_at=160.0)

        deltas, _, _ = lr._deltas_for_window(archive, 100.0, 200.0)
        self.assertEqual([delta.reset for delta in deltas], [False, True])
        diagnostic = lr.build_diagnostic(archive, 100.0, 200.0)
        self.assertEqual(diagnostic.proven_attempts, 4.0)
        self.assertEqual(diagnostic.proven_success_receipts, 4.0)
        self.assertEqual(diagnostic.proven_attempt_seconds, 2.2)

    def test_labelled_series_selection(self):
        registry, summary, histogram = build_registry()
        summary.labels('/a').observe(0.5)
        summary.labels('/b').observe(8.0)
        histogram.labels('/a').observe(0.5)
        archive = lr.ScrapeArchive()
        archive.record_scrape(registry, captured_at=110.0)
        diagnostic = lr.build_diagnostic(
            archive, 100.0, 200.0, labels={'route': '/a'})
        self.assertEqual(diagnostic.labels, {'route': '/a'})
        self.assertEqual(diagnostic.proven_attempts, 1.0)
        self.assertEqual(diagnostic.proven_success_receipts, 1.0)
        with self.assertRaises(ValueError):
            lr.build_diagnostic(archive, 100.0, 200.0)


class LedgerTest(unittest.TestCase):
    def test_late_exception_only_enters_later_diagnostic(self):
        registry, summary, histogram = build_registry()
        archive = lr.ScrapeArchive()
        archive.record_scrape(registry, captured_at=90.0)
        summary.labels('/a').observe(8.0)
        archive.record_scrape(registry, captured_at=150.0)

        with tempfile.TemporaryDirectory() as directory:
            ledger = lr.ExceptionLedger(directory)
            diagnostics_dir = os.path.join(directory, 'diagnostics')
            first_path = lr.issue_diagnostic(
                archive, 100.0, 200.0, diagnostics_dir,
                ledger=ledger, issued_at=151.0)
            with open(first_path, encoding='utf-8') as handle:
                first_payload = json.load(handle)
            self.assertEqual(first_payload['ledger_entries'], [])

            # Explicit exception evidence arrives late, but inside the window.
            ledger.add(
                lr.EvidenceKind.EXCEPTION,
                observed_at=149.0,
                message_id='msg-7',
                error_type='TimeoutError',
            )
            second_path = lr.issue_diagnostic(
                archive, 100.0, 200.0, diagnostics_dir,
                ledger=ledger, issued_at=180.0)
            self.assertNotEqual(first_path, second_path)
            with open(first_path, encoding='utf-8') as handle:
                self.assertEqual(json.load(handle)['ledger_entries'], [])
            with open(second_path, encoding='utf-8') as handle:
                second_payload = json.load(handle)
            self.assertEqual(
                second_payload['ledger_entries'][0]['error_type'],
                'TimeoutError')

            # Evidence for this shift does not touch another window.
            other = lr.build_diagnostic(archive, 200.0, 300.0, ledger)
            self.assertEqual(other.ledger_entries, ())

    def test_ledger_reopens_and_filters_by_window(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = lr.ExceptionLedger(directory)
            ledger.add(lr.EvidenceKind.EXCEPTION, observed_at=150.0)
            ledger.add(lr.EvidenceKind.REDELIVERY, observed_at=250.0)
            reopened = lr.ExceptionLedger(directory)
            self.assertEqual(len(reopened.entries()), 2)
            self.assertEqual(
                len(reopened.entries_for_window(100.0, 200.0)), 1)
            self.assertEqual(
                reopened.entries_for_window(100.0, 200.0)[0].kind,
                lr.EvidenceKind.EXCEPTION)


class SerializationTest(unittest.TestCase):
    def test_payload_is_json_serializable_and_text_renders(self):
        registry, summary, histogram = build_registry()
        summary.labels('/a').observe(8.0)
        archive = lr.ScrapeArchive()
        archive.record_scrape(registry, captured_at=110.0)
        diagnostic = lr.build_diagnostic(archive, 100.0, 200.0)
        payload = lr.diagnostic_to_dict(diagnostic)
        encoded = json.dumps(payload)
        self.assertIn('proven_success_tail', encoded)
        self.assertIn('inconclusive_ranges', encoded)
        text = lr.render_report_text(diagnostic)
        self.assertIn('non-success attempts', text)
        self.assertIn(diagnostic.status.value, text)


if __name__ == '__main__':
    unittest.main()
