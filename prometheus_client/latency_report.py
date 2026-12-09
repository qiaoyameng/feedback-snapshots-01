"""Reopenable latency diagnostics built from archived Prometheus scrapes.

Two instrumented columns are reconciled here without ever merging them:

* the Summary records every processed call attempt, including calls that
  failed after a slow invocation;
* the Histogram only receives a sample when a real success receipt exists.

Because the two streams do not observe the same events, treating them as one
population can produce a weekly report whose count, total time and P95 look
plausible while mixing slow failures with successes or counting redelivered
receipts as new measurements.  This module keeps the evidence separate:

1. the proven success tail, backed by Histogram buckets;
2. the proven set of all attempts, backed by the Summary count and sum;
3. the ranges that the scraped evidence cannot settle, together with the
   scenarios that remain possible.

Scrapes are archived as raw exposition text, so a diagnostic can always be
reopened and traced back to exactly what every scrape left behind.  Explicit
exception evidence is kept in a separate append-only ledger: late entries only
appear in diagnostics issued afterwards, and evidence for one shift never
forces historical windows to be recalculated.
"""

from dataclasses import dataclass, asdict
from enum import Enum
import json
import math
import os
import tempfile
import time
from typing import (
    Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union,
)
from uuid import uuid4

from .exposition import generate_latest
from .parser import text_string_to_metric_families
from .registry import CollectorRegistry

SCHEMA_VERSION = 1
SCRAPES_DIR = 'scrapes'
LEDGER_FILE = 'ledger.jsonl'
META_FILE = 'meta.json'


class EvidenceStatus(str, Enum):
    """Classification of a diagnostic window.

    Scraped counters alone can only prove two one-sided statements: more
    Summary attempts than receipts prove non-success attempts, and more
    receipts than attempts prove redeliveries.  Equal counts never rule out a
    balanced mix of the two, so that case stays inconclusive.
    """

    # Summary attempts exist without a matching success receipt, e.g. slow
    # calls that raised.  The failure is backed by Summary evidence.
    PROVEN_NON_SUCCESS_ATTEMPTS = 'proven_non_success_attempts'
    # More receipts than attempts: receipts exist without a new invocation,
    # i.e. redelivered success receipts.
    PROVEN_REDELIVERY = 'proven_redelivery'
    # Scraped counts do not settle what happened; plausible scenarios are
    # reported as ranges instead of a single number.
    INCONCLUSIVE = 'inconclusive'


class EvidenceKind(str, Enum):
    """Kind of explicit out-of-band evidence held in the ledger."""

    EXCEPTION = 'exception'
    REDELIVERY = 'redelivery'


@dataclass(frozen=True)
class ScrapeRecord:
    """One archived scrape: raw exposition text plus capture metadata."""

    scrape_id: str
    captured_at: float
    text: str


@dataclass(frozen=True)
class BucketPoint:
    """Cumulative Histogram bucket value at one scrape."""

    upper_bound: float
    cumulative: float


@dataclass(frozen=True)
class SeriesSnapshot:
    """What one metric series looked like in a single scrape."""

    labels: Mapping[str, str]
    count: float
    total: float
    buckets: Tuple[BucketPoint, ...] = ()


@dataclass(frozen=True)
class ScrapeEvidence:
    """The Summary/Histogram records a single scrape actually left behind."""

    scrape_id: str
    captured_at: float
    summary: Optional[SeriesSnapshot]
    histogram: Optional[SeriesSnapshot]


@dataclass(frozen=True)
class SeriesDelta:
    """Counter growth between two consecutive scrapes for one series."""

    labels: Mapping[str, str]
    attempts: float
    attempt_seconds: float
    success_receipts: float
    success_seconds: float
    bucket_growth: Tuple[float, ...]
    reset: bool


@dataclass(frozen=True)
class QuantileRange:
    """Inclusive lower bound and an upper bound.

    ``upper is None`` means the tail is open towards +Inf, which happens when
    the quantile can only be located inside the +Inf bucket.
    """

    lower: float
    upper: Optional[float]


@dataclass(frozen=True)
class ExceptionEvidence:
    """Explicit evidence attached to one window, never edited after writing."""

    entry_id: str
    observed_at: float
    kind: EvidenceKind
    message_id: str = ''
    scrape_id: str = ''
    error_type: str = ''
    detail: str = ''


@dataclass(frozen=True)
class InconclusiveRanges:
    """Ranges and scenarios that scraped evidence alone cannot settle."""

    possible_failed_attempts: Tuple[float, float]
    possible_redelivered_receipts: Tuple[float, float]
    all_attempts_succeeded_possible: bool
    all_receipts_redelivered_possible: bool
    plausible_attempt_p95: Optional[QuantileRange]


@dataclass(frozen=True)
class WindowDiagnostic:
    """Full diagnostic for one label series over one time window."""

    labels: Mapping[str, str]
    status: EvidenceStatus
    proven_attempts: float
    proven_attempt_seconds: float
    proven_success_receipts: float
    proven_success_seconds: float
    proven_non_success_attempts: float
    proven_p95: Optional[QuantileRange]
    inconclusive: InconclusiveRanges
    ledger_entries: Tuple[ExceptionEvidence, ...]
    scrapes: Tuple[ScrapeEvidence, ...]


def _series_key(labels: Mapping[str, str], drop: str) -> frozenset:
    return frozenset((k, v) for k, v in labels.items() if k != drop)


def _labels_without(labels: Mapping[str, str], drop: str) -> Dict[str, str]:
    return {k: v for k, v in labels.items() if k != drop}


def _snapshot_families(text: str) -> Dict[str, Dict[frozenset, SeriesSnapshot]]:
    """Parse scrape text into Summary/Histogram snapshots keyed by series."""

    summaries: Dict[frozenset, SeriesSnapshot] = {}
    histograms: Dict[frozenset, SeriesSnapshot] = {}
    for family in text_string_to_metric_families(text):
        if family.type == 'summary':
            counts: Dict[frozenset, float] = {}
            totals: Dict[frozenset, float] = {}
            label_sets: Dict[frozenset, Dict[str, str]] = {}
            for sample in family.samples:
                if sample.name == family.name + '_count':
                    key = _series_key(sample.labels, 'quantile')
                    counts[key] = sample.value
                    label_sets[key] = _labels_without(sample.labels, 'quantile')
                elif sample.name == family.name + '_sum':
                    key = _series_key(sample.labels, 'quantile')
                    totals[key] = sample.value
                    label_sets[key] = _labels_without(sample.labels, 'quantile')
            for key, count in counts.items():
                summaries[key] = SeriesSnapshot(
                    labels=label_sets[key],
                    count=count,
                    total=totals.get(key, 0.0),
                )
        elif family.type == 'histogram':
            h_counts: Dict[frozenset, float] = {}
            h_totals: Dict[frozenset, float] = {}
            h_buckets: Dict[frozenset, List[BucketPoint]] = {}
            h_labels: Dict[frozenset, Dict[str, str]] = {}
            for sample in family.samples:
                if sample.name == family.name + '_bucket':
                    key = _series_key(sample.labels, 'le')
                    h_labels[key] = _labels_without(sample.labels, 'le')
                    bound_text = sample.labels['le']
                    bound = math.inf if bound_text == '+Inf' else float(bound_text)
                    h_buckets.setdefault(key, []).append(
                        BucketPoint(bound, sample.value))
                elif sample.name == family.name + '_count':
                    key = _series_key(sample.labels, 'le')
                    h_counts[key] = sample.value
                    h_labels[key] = dict(sample.labels)
                elif sample.name == family.name + '_sum':
                    key = _series_key(sample.labels, 'le')
                    h_totals[key] = sample.value
                    h_labels[key] = dict(sample.labels)
            for key, points in h_buckets.items():
                ordered = tuple(sorted(points, key=lambda point: point.upper_bound))
                histograms[key] = SeriesSnapshot(
                    labels=h_labels[key],
                    count=h_counts.get(key, ordered[-1].cumulative),
                    total=h_totals.get(key, 0.0),
                    buckets=ordered,
                )
    return {'summary': summaries, 'histogram': histograms}


def _counter_delta(previous: float, current: float) -> Tuple[float, bool]:
    """Growth of a counter, honouring counter resets between scrapes."""

    if current < previous:
        return current, True
    return current - previous, False


def _bucket_growth(
    previous: Sequence[BucketPoint],
    current: Sequence[BucketPoint],
) -> Tuple[Tuple[float, ...], bool]:
    if not previous:
        return tuple(point.cumulative for point in current), False
    reset = any(
        now.cumulative < old.cumulative
        for old, now in zip(previous, current)
    )
    if reset:
        return tuple(point.cumulative for point in current), True
    return tuple(
        now.cumulative - old.cumulative
        for old, now in zip(previous, current)
    ), False


def _select_series(
    snapshots: Mapping[frozenset, SeriesSnapshot],
    labels: Optional[Mapping[str, str]],
) -> Optional[SeriesSnapshot]:
    if not snapshots:
        return None
    if labels is None:
        if len(snapshots) > 1:
            raise ValueError(
                'Multiple label series found; pass labels to select one')
        return next(iter(snapshots.values()))
    wanted = frozenset(labels.items())
    return snapshots.get(wanted)


def quantile_interval(
    bucket_growth: Sequence[float],
    upper_bounds: Sequence[float],
    quantile: float,
) -> Optional[QuantileRange]:
    """Locate a quantile inside Histogram buckets as a bounded interval.

    ``bucket_growth`` holds cumulative bucket counts, matching the Prometheus
    Histogram exposition: each entry is the number of observations at or below
    its upper bound.  Only observations with a success receipt are represented,
    so the result is a statement about the proven success tail, never about
    failed attempts.
    """

    if not bucket_growth:
        return None
    # +Inf is the last bound and holds the total number of observations.
    total = bucket_growth[-1]
    if total <= 0:
        return None
    target = math.ceil(quantile * total)
    previous_bound = 0.0
    for bound, cumulative in zip(upper_bounds, bucket_growth):
        if cumulative >= target:
            return QuantileRange(previous_bound, None if math.isinf(bound) else bound)
        previous_bound = bound
    return QuantileRange(previous_bound, None)


class ScrapeArchive:
    """Append-only, reopenable archive of raw Prometheus scrapes."""

    def __init__(self, directory: Optional[str] = None) -> None:
        self._directory = directory
        self._records: List[ScrapeRecord] = []
        self._sequence = 0
        if directory is not None:
            self._load()

    @property
    def directory(self) -> Optional[str]:
        return self._directory

    def records(self) -> Tuple[ScrapeRecord, ...]:
        return tuple(self._records)

    def record_scrape(
        self,
        source: Union[CollectorRegistry, bytes, str],
        captured_at: Optional[float] = None,
    ) -> ScrapeRecord:
        """Archive one scrape from a registry or raw exposition text."""

        if isinstance(source, CollectorRegistry):
            text = generate_latest(source).decode('utf-8')
        elif isinstance(source, bytes):
            text = source.decode('utf-8')
        else:
            text = source
        if captured_at is None:
            captured_at = time.time()
        self._sequence += 1
        record = ScrapeRecord(
            scrape_id='scrape-{:06d}'.format(self._sequence),
            captured_at=float(captured_at),
            text=text,
        )
        self._records.append(record)
        if self._directory is not None:
            self._persist_record(record)
        return record

    def evidence(
        self,
        labels: Optional[Mapping[str, str]] = None,
    ) -> Tuple[ScrapeEvidence, ...]:
        """Return the per-scrape Summary/Histogram records left behind."""

        result = []
        for record in self._records:
            families = _snapshot_families(record.text)
            summary = _select_series(families['summary'], labels)
            histogram = _select_series(families['histogram'], labels)
            result.append(ScrapeEvidence(
                scrape_id=record.scrape_id,
                captured_at=record.captured_at,
                summary=summary,
                histogram=histogram,
            ))
        return tuple(result)

    def _load(self) -> None:
        assert self._directory is not None
        scrapes_dir = os.path.join(self._directory, SCRAPES_DIR)
        meta_path = os.path.join(self._directory, META_FILE)
        if not os.path.isdir(scrapes_dir):
            os.makedirs(scrapes_dir, exist_ok=True)
            self._write_meta()
            return
        for filename in sorted(os.listdir(scrapes_dir)):
            if not filename.endswith('.json'):
                continue
            with open(os.path.join(scrapes_dir, filename), encoding='utf-8') as handle:
                payload = json.load(handle)
            self._records.append(ScrapeRecord(
                scrape_id=payload['scrape_id'],
                captured_at=float(payload['captured_at']),
                text=payload['text'],
            ))
        if os.path.exists(meta_path):
            with open(meta_path, encoding='utf-8') as handle:
                self._sequence = int(json.load(handle)['sequence'])
        else:
            self._sequence = len(self._records)
            self._write_meta()

    def _persist_record(self, record: ScrapeRecord) -> None:
        assert self._directory is not None
        scrapes_dir = os.path.join(self._directory, SCRAPES_DIR)
        os.makedirs(scrapes_dir, exist_ok=True)
        filename = '{}.json'.format(record.scrape_id)
        self._atomic_write(
            os.path.join(scrapes_dir, filename),
            {
                'scrape_id': record.scrape_id,
                'captured_at': record.captured_at,
                'text': record.text,
            },
        )
        self._write_meta()

    def _write_meta(self) -> None:
        assert self._directory is not None
        self._atomic_write(
            os.path.join(self._directory, META_FILE),
            {'sequence': self._sequence},
        )

    @staticmethod
    def _atomic_write(path: str, payload: Mapping[str, Any]) -> None:
        directory = os.path.dirname(path)
        fd, tmp_path = tempfile.mkstemp(dir=directory, suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump(payload, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
        except BaseException:
            os.unlink(tmp_path)
            raise


def reopen_archive(directory: str) -> ScrapeArchive:
    """Reopen a previously persisted scrape archive."""

    return ScrapeArchive(directory)


class ExceptionLedger:
    """Append-only ledger of explicit exception and redelivery evidence."""

    def __init__(self, directory: Optional[str] = None) -> None:
        self._directory = directory
        self._entries: List[ExceptionEvidence] = []
        if directory is not None:
            self._load()

    def add(
        self,
        kind: EvidenceKind,
        observed_at: float,
        message_id: str = '',
        scrape_id: str = '',
        error_type: str = '',
        detail: str = '',
    ) -> ExceptionEvidence:
        entry = ExceptionEvidence(
            entry_id=uuid4().hex,
            observed_at=float(observed_at),
            kind=kind,
            message_id=message_id,
            scrape_id=scrape_id,
            error_type=error_type,
            detail=detail,
        )
        self._entries.append(entry)
        if self._directory is not None:
            self._append(entry)
        return entry

    def entries(self) -> Tuple[ExceptionEvidence, ...]:
        return tuple(self._entries)

    def entries_for_window(
        self,
        start: float,
        end: float,
    ) -> Tuple[ExceptionEvidence, ...]:
        return tuple(
            entry for entry in self._entries
            if start <= entry.observed_at < end
        )

    def _load(self) -> None:
        assert self._directory is not None
        path = os.path.join(self._directory, LEDGER_FILE)
        if not os.path.exists(path):
            return
        with open(path, encoding='utf-8') as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                payload = json.loads(line)
                self._entries.append(ExceptionEvidence(
                    entry_id=payload['entry_id'],
                    observed_at=float(payload['observed_at']),
                    kind=EvidenceKind(payload['kind']),
                    message_id=payload.get('message_id', ''),
                    scrape_id=payload.get('scrape_id', ''),
                    error_type=payload.get('error_type', ''),
                    detail=payload.get('detail', ''),
                ))

    def _append(self, entry: ExceptionEvidence) -> None:
        assert self._directory is not None
        os.makedirs(self._directory, exist_ok=True)
        path = os.path.join(self._directory, LEDGER_FILE)
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(asdict(entry), sort_keys=True) + '\n')
            handle.flush()
            os.fsync(handle.fileno())


def _deltas_for_window(
    archive: ScrapeArchive,
    start: float,
    end: float,
    labels: Optional[Mapping[str, str]] = None,
) -> Tuple[List[SeriesDelta], List[ScrapeEvidence], Tuple[float, ...]]:
    records = [
        record for record in archive.records()
        if record.captured_at < end
    ]
    previous_snapshots: Dict[frozenset, Dict[str, Optional[SeriesSnapshot]]] = {}
    deltas: List[SeriesDelta] = []
    evidence: List[ScrapeEvidence] = []
    bounds: Tuple[float, ...] = ()
    for record in records:
        families = _snapshot_families(record.text)
        summary_map = families['summary']
        histogram_map = families['histogram']
        keys = set(summary_map) | set(histogram_map)
        in_window = start <= record.captured_at < end
        if in_window:
            evidence.append(ScrapeEvidence(
                scrape_id=record.scrape_id,
                captured_at=record.captured_at,
                summary=_select_series(summary_map, labels),
                histogram=_select_series(histogram_map, labels),
            ))
        for key in keys:
            summary = summary_map.get(key)
            histogram = histogram_map.get(key)
            if labels is not None and key != frozenset(labels.items()):
                previous_snapshots[key] = {
                    'summary': summary,
                    'histogram': histogram,
                }
                continue
            if histogram is not None and not bounds:
                bounds = tuple(point.upper_bound for point in histogram.buckets)
            previous = previous_snapshots.get(key, {})
            prev_summary = previous.get('summary')
            prev_histogram = previous.get('histogram')
            if not in_window:
                previous_snapshots[key] = {
                    'summary': summary,
                    'histogram': histogram,
                }
                continue
            attempts, attempt_reset = _counter_delta(
                prev_summary.count if prev_summary else 0.0,
                summary.count if summary else 0.0,
            )
            attempt_seconds, seconds_reset = _counter_delta(
                prev_summary.total if prev_summary else 0.0,
                summary.total if summary else 0.0,
            )
            receipts, receipt_reset = _counter_delta(
                prev_histogram.count if prev_histogram else 0.0,
                histogram.count if histogram else 0.0,
            )
            success_seconds, success_seconds_reset = _counter_delta(
                prev_histogram.total if prev_histogram else 0.0,
                histogram.total if histogram else 0.0,
            )
            if histogram is not None and prev_histogram is not None:
                bucket_growth, bucket_reset = _bucket_growth(
                    prev_histogram.buckets, histogram.buckets)
            elif histogram is not None:
                bucket_growth = tuple(
                    point.cumulative for point in histogram.buckets)
                bucket_reset = False
            else:
                bucket_growth = ()
                bucket_reset = False
            reset = any((
                attempt_reset, seconds_reset, receipt_reset,
                success_seconds_reset, bucket_reset,
            ))
            series_labels = (
                (histogram.labels if histogram is not None else None)
                or (summary.labels if summary is not None else None)
                or {}
            )
            deltas.append(SeriesDelta(
                labels=dict(series_labels),
                attempts=attempts,
                attempt_seconds=attempt_seconds,
                success_receipts=receipts,
                success_seconds=success_seconds,
                bucket_growth=bucket_growth,
                reset=reset,
            ))
            previous_snapshots[key] = {
                'summary': summary,
                'histogram': histogram,
            }
    return deltas, evidence, bounds


def build_diagnostic(
    archive: ScrapeArchive,
    start: float,
    end: float,
    ledger: Optional[ExceptionLedger] = None,
    labels: Optional[Mapping[str, str]] = None,
) -> WindowDiagnostic:
    """Reconcile Summary attempts with Histogram receipts for one window."""

    deltas, evidence, bounds = _deltas_for_window(
        archive, start, end, labels)
    ledger_entries = (
        ledger.entries_for_window(start, end) if ledger is not None else ()
    )
    if not deltas:
        empty = InconclusiveRanges(
            possible_failed_attempts=(0.0, 0.0),
            possible_redelivered_receipts=(0.0, 0.0),
            all_attempts_succeeded_possible=True,
            all_receipts_redelivered_possible=False,
            plausible_attempt_p95=None,
        )
        return WindowDiagnostic(
            labels=dict(labels or {}),
            status=EvidenceStatus.INCONCLUSIVE,
            proven_attempts=0.0,
            proven_attempt_seconds=0.0,
            proven_success_receipts=0.0,
            proven_success_seconds=0.0,
            proven_non_success_attempts=0.0,
            proven_p95=None,
            inconclusive=empty,
            ledger_entries=ledger_entries,
            scrapes=tuple(evidence),
        )

    series_labels = dict(deltas[0].labels)
    for extra in deltas[1:]:
        if dict(extra.labels) != series_labels:
            raise ValueError(
                'Use one diagnostic call per label series; '
                'multiple series were observed in this window')

    attempts = sum(item.attempts for item in deltas)
    attempt_seconds = sum(item.attempt_seconds for item in deltas)
    receipts = sum(item.success_receipts for item in deltas)
    success_seconds = sum(item.success_seconds for item in deltas)
    bucket_growth = [0.0] * len(bounds)
    for item in deltas:
        for index, value in enumerate(item.bucket_growth):
            bucket_growth[index] += value

    proven_p95 = quantile_interval(bucket_growth, bounds, 0.95)
    non_success = max(0.0, attempts - receipts)
    redelivery_gap = max(0.0, receipts - attempts)

    confirmed_exceptions = sum(
        1 for entry in ledger_entries
        if entry.kind == EvidenceKind.EXCEPTION)
    confirmed_redeliveries = sum(
        1 for entry in ledger_entries
        if entry.kind == EvidenceKind.REDELIVERY)

    failures_lower = max(non_success, float(confirmed_exceptions))
    failures_upper = attempts
    redeliveries_lower = max(redelivery_gap, float(confirmed_redeliveries))
    redeliveries_upper = receipts

    # Every attempt can still have succeeded as long as no attempt is proven
    # non-successful; extra redelivered receipts do not rule that out.
    all_success_possible = (
        non_success == 0.0 and confirmed_exceptions == 0
    )
    all_redelivered_possible = receipts > 0

    if proven_p95 is not None and non_success > 0:
        plausible_p95 = QuantileRange(proven_p95.lower, None)
    else:
        plausible_p95 = proven_p95

    inconclusive = InconclusiveRanges(
        possible_failed_attempts=(failures_lower, failures_upper),
        possible_redelivered_receipts=(
            redeliveries_lower, redeliveries_upper),
        all_attempts_succeeded_possible=all_success_possible,
        all_receipts_redelivered_possible=all_redelivered_possible,
        plausible_attempt_p95=plausible_p95,
    )

    if non_success > 0:
        status = EvidenceStatus.PROVEN_NON_SUCCESS_ATTEMPTS
    elif redelivery_gap > 0:
        status = EvidenceStatus.PROVEN_REDELIVERY
    else:
        status = EvidenceStatus.INCONCLUSIVE

    return WindowDiagnostic(
        labels=series_labels,
        status=status,
        proven_attempts=attempts,
        proven_attempt_seconds=attempt_seconds,
        proven_success_receipts=receipts,
        proven_success_seconds=success_seconds,
        proven_non_success_attempts=non_success,
        proven_p95=proven_p95,
        inconclusive=inconclusive,
        ledger_entries=ledger_entries,
        scrapes=tuple(evidence),
    )


def _quantile_to_dict(value: Optional[QuantileRange]) -> Optional[Dict[str, Any]]:
    if value is None:
        return None
    return {'lower': value.lower, 'upper': value.upper}


def diagnostic_to_dict(diagnostic: WindowDiagnostic) -> Dict[str, Any]:
    """JSON-serialisable view of a diagnostic, deterministic and reopenable."""

    return {
        'schema_version': SCHEMA_VERSION,
        'labels': dict(diagnostic.labels),
        'status': diagnostic.status.value,
        'proven_success_tail': {
            'receipts': diagnostic.proven_success_receipts,
            'seconds': diagnostic.proven_success_seconds,
            'p95': _quantile_to_dict(diagnostic.proven_p95),
        },
        'proven_attempts': {
            'attempts': diagnostic.proven_attempts,
            'seconds': diagnostic.proven_attempt_seconds,
            'non_success_attempts': diagnostic.proven_non_success_attempts,
        },
        'inconclusive_ranges': {
            'possible_failed_attempts': list(
                diagnostic.inconclusive.possible_failed_attempts),
            'possible_redelivered_receipts': list(
                diagnostic.inconclusive.possible_redelivered_receipts),
            'all_attempts_succeeded_possible':
                diagnostic.inconclusive.all_attempts_succeeded_possible,
            'all_receipts_redelivered_possible':
                diagnostic.inconclusive.all_receipts_redelivered_possible,
            'plausible_attempt_p95': _quantile_to_dict(
                diagnostic.inconclusive.plausible_attempt_p95),
        },
        'ledger_entries': [
            {
                'entry_id': entry.entry_id,
                'observed_at': entry.observed_at,
                'kind': entry.kind.value,
                'message_id': entry.message_id,
                'scrape_id': entry.scrape_id,
                'error_type': entry.error_type,
                'detail': entry.detail,
            }
            for entry in diagnostic.ledger_entries
        ],
        'scrape_records': [
            {
                'scrape_id': item.scrape_id,
                'captured_at': item.captured_at,
                'summary': None if item.summary is None else {
                    'labels': dict(item.summary.labels),
                    'count': item.summary.count,
                    'sum': item.summary.total,
                },
                'histogram': None if item.histogram is None else {
                    'labels': dict(item.histogram.labels),
                    'count': item.histogram.count,
                    'sum': item.histogram.total,
                    'buckets': [
                        {
                            'le': ('+Inf' if math.isinf(point.upper_bound)
                                   else point.upper_bound),
                            'cumulative': point.cumulative,
                        }
                        for point in item.histogram.buckets
                    ],
                },
            }
            for item in diagnostic.scrapes
        ],
    }


def render_report_text(diagnostic: WindowDiagnostic) -> str:
    """Human-readable weekly report section for one label series."""

    lines = [
        'latency diagnostic for {}'.format(
            dict(diagnostic.labels) if diagnostic.labels else '(unlabelled)'),
        'status: {}'.format(diagnostic.status.value),
        'proven attempts: {} calls, {} seconds'.format(
            diagnostic.proven_attempts, diagnostic.proven_attempt_seconds),
        'proven success receipts: {} calls, {} seconds'.format(
            diagnostic.proven_success_receipts,
            diagnostic.proven_success_seconds),
        'proven non-success attempts: {}'.format(
            diagnostic.proven_non_success_attempts),
    ]
    if diagnostic.proven_p95 is None:
        lines.append('proven success P95: no success receipts')
    else:
        upper = (
            '+Inf' if diagnostic.proven_p95.upper is None
            else diagnostic.proven_p95.upper
        )
        lines.append('proven success P95 interval: [{}, {}]'.format(
            diagnostic.proven_p95.lower, upper))
    ranges = diagnostic.inconclusive
    lines.append('possible failed attempts: {} to {}'.format(
        *ranges.possible_failed_attempts))
    lines.append('possible redelivered receipts: {} to {}'.format(
        *ranges.possible_redelivered_receipts))
    lines.append('ledger entries attached: {}'.format(
        len(diagnostic.ledger_entries)))
    return '\n'.join(lines)


def issue_diagnostic(
    archive: ScrapeArchive,
    start: float,
    end: float,
    output_directory: str,
    ledger: Optional[ExceptionLedger] = None,
    labels: Optional[Mapping[str, str]] = None,
    issued_at: Optional[float] = None,
) -> str:
    """Write an immutable diagnostic file; late evidence needs a new issue."""

    diagnostic = build_diagnostic(archive, start, end, ledger, labels)
    payload = diagnostic_to_dict(diagnostic)
    if issued_at is None:
        issued_at = time.time()
    os.makedirs(output_directory, exist_ok=True)
    filename = 'diagnostic-{:.0f}-{}.json'.format(issued_at, uuid4().hex[:8])
    path = os.path.join(output_directory, filename)
    fd, tmp_path = tempfile.mkstemp(
        dir=output_directory, suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(payload, handle, sort_keys=True, indent=2)
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        os.unlink(tmp_path)
        raise
    return path
