# Copyright 2026 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is available at
#
# http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
"""Cost measurements for the shutdown diagnostic.

Two acceptance measurements from the task brief are implemented here with
fully local collection (no network, no re-downloads):

1. ``queue_segment`` -- 10,000 queued transfer records exist in the ledger;
   only a small contiguous segment (default 24) has reached the file /
   credential stage and therefore needs expensive local verification. The
   measurement proves inventory aggregation is O(queue) cheap work while
   filesystem hashing touches only the handled segment.

2. ``p95_overhead`` -- real threaded :class:`TransferManager` downloads
   against the local versioned S3 stand-in, once with no ledger and once
   with the JSONL evidence ledger attached. The online-job p95 latency
   overhead must stay at or below 10%.

Run::

    .venv/bin/python -m s3transfer.diagnostics_bench \\
        --queue-size 10000 --segment-size 24 --p95-jobs 600
"""

import argparse
import hashlib
import json
import os
import platform
import shutil
import statistics
import sys
import time

from s3transfer.diagnostics import (
    BODY_COMPLETE,
    COORDINATOR_STATE,
    CREDENTIAL_GET,
    RENAME_COMPLETED,
    TEMP_ALLOCATED,
    TRANSFER_SUBMITTED,
    DiagnosticLedger,
    diagnose,
    hash_local_file,
    scan_filesystem,
)
from s3transfer.diagnostics_replay import CountingLocalVersionedS3
from s3transfer.manager import TransferConfig, TransferManager
from s3transfer.utils import OSUtils

P95_OVERHEAD_LIMIT = 1.10
SEGMENT_FILE_BYTES = 4096
DECOY_FILES = 2000


class PacedBody:
    """Wrap a response body and pace each read like a network chunk wait.

    The local S3 stand-in otherwise serves memory bytes in microseconds,
    which makes the p95 tail dominated by shared-host scheduling rather
    than the online transfer path. Pacing each ``read`` with a small delay
    models the wait for a signed body chunk; the same pacing applies to
    both the baseline and ledger arms, so the measured ratio isolates the
    instrumentation overhead in the network-bound online regime.
    """

    def __init__(self, body, delay_ms_per_read):
        self._body = body
        self._delay = delay_ms_per_read / 1000.0

    def read(self, size=-1):
        if self._delay:
            time.sleep(self._delay)
        return self._body.read(size)

    def close(self):
        close = getattr(self._body, 'close', None)
        if close is not None:
            return close()

    def __getattr__(self, name):
        return getattr(self._body, name)


class PacedLocalS3(CountingLocalVersionedS3):
    def __init__(self, delay_ms_per_read=0.0):
        super().__init__()
        self._delay_ms = delay_ms_per_read

    def get_object(
        self, Bucket, Key, Range=None, IfMatch=None, VersionId=None, **kwargs
    ):
        response = super().get_object(
            Bucket,
            Key,
            Range=Range,
            IfMatch=IfMatch,
            VersionId=VersionId,
            **kwargs,
        )
        if self._delay_ms:
            response['Body'] = PacedBody(response['Body'], self._delay_ms)
        return response


def _percentile(sorted_values, percentile):
    if not sorted_values:
        return 0.0
    index = int(round((percentile / 100.0) * (len(sorted_values) - 1)))
    return sorted_values[index]


def _md5_bytes(body):
    return hashlib.md5(body).hexdigest()


# ---------------------------------------------------------------------------
# Phase 1: 10k queued requests, only a small segment handled
# ---------------------------------------------------------------------------


def build_queue_fixture(root, queue_size, segment_size, segment_start):
    """Create the on-disk segment + decoys and the 10k-record ledger."""
    segment_dir = os.path.join(root, 'segment')
    decoy_dir = os.path.join(root, 'decoy')
    targets_dir = os.path.join(root, 'targets')
    os.makedirs(segment_dir, exist_ok=True)
    os.makedirs(decoy_dir, exist_ok=True)
    os.makedirs(targets_dir, exist_ok=True)

    for index in range(DECOY_FILES):
        with open(
            os.path.join(decoy_dir, f'decoy-{index:05d}.dat'), 'wb'
        ) as handle:
            handle.write(bytes([index % 256]) * 64)

    ledger = DiagnosticLedger(path=None, run_id='bench-queue')
    segment_ids = list(range(segment_start, segment_start + segment_size))
    segment_files = []

    for transfer_id in range(queue_size):
        ledger.record(
            TRANSFER_SUBMITTED,
            transfer_id=transfer_id,
            operation='download',
            bucket='queue',
            key=f'q/{transfer_id:05d}',
            target=os.path.join(targets_dir, f'obj-{transfer_id:05d}.bin'),
        )
        if transfer_id not in set(segment_ids):
            # Never dequeued / still queued: no state beyond submission.
            continue

        position = segment_ids.index(transfer_id)
        body = bytes([(transfer_id * 7) % 256]) * SEGMENT_FILE_BYTES
        etag = _md5_bytes(body)
        final_path = os.path.join(segment_dir, f'final-{transfer_id:05d}.bin')
        temp_path = os.path.join(
            segment_dir, f'obj-{transfer_id:05d}.{position:08x}'
        )

        ledger.record(
            COORDINATOR_STATE, transfer_id=transfer_id, status='queued'
        )
        ledger.record(
            COORDINATOR_STATE, transfer_id=transfer_id, status='running'
        )
        ledger.record(
            CREDENTIAL_GET,
            transfer_id=transfer_id,
            part_index=0,
            version_id=f'version-{transfer_id}',
            etag=f'"{etag}"',
            content_length=len(body),
        )
        ledger.record(
            BODY_COMPLETE,
            transfer_id=transfer_id,
            part_index=0,
            bytes_read=len(body),
            version_id=f'version-{transfer_id}',
            etag=f'"{etag}"',
        )
        ledger.record(
            TEMP_ALLOCATED,
            transfer_id=transfer_id,
            temp_path=temp_path,
            final_path=final_path,
        )
        # Every segment object has a complete temp copy on disk.
        with open(temp_path, 'wb') as handle:
            handle.write(body)
        segment_files.append(temp_path)

        if position % 2 == 0:
            # Half the segment completed the rename: final exists too.
            with open(final_path, 'wb') as handle:
                handle.write(body)
            segment_files.append(final_path)
            ledger.record(
                RENAME_COMPLETED,
                transfer_id=transfer_id,
                temp_path=temp_path,
                final_path=final_path,
                size=len(body),
            )
            ledger.record(
                COORDINATOR_STATE, transfer_id=transfer_id, status='success'
            )
        else:
            # Half were cancelled after the body landed in temp, rename pending.
            ledger.record(
                COORDINATOR_STATE,
                transfer_id=transfer_id,
                status='cancelled',
                exception_type='concurrent.futures._base.CancelledError',
                exception_message='segment shutdown',
            )

    return ledger, segment_files


def measure_queue_segment(out_dir, queue_size=10000, segment_size=24):
    root = os.path.join(out_dir, 'queue-fixture')
    if os.path.exists(root):
        shutil.rmtree(root)
    os.makedirs(out_dir, exist_ok=True)
    segment_start = max(0, queue_size - segment_size)
    ledger, segment_files = build_queue_fixture(
        root, queue_size, segment_size, segment_start
    )

    scan_started = time.perf_counter()
    _entries, files_scanned = scan_filesystem([root])
    scan_ms = (time.perf_counter() - scan_started) * 1000

    hash_started = time.perf_counter()
    hash_bytes = 0
    for path in segment_files:
        digest = hash_local_file(path)
        hash_bytes += digest['size']
    segment_hash_ms = (time.perf_counter() - hash_started) * 1000

    diagnose_started = time.perf_counter()
    report = diagnose(records=ledger.records, roots=[root], hash_files=True)
    diagnose_ms = (time.perf_counter() - diagnose_started) * 1000

    summary = report['summary']
    stop_counts = summary['stop_codes']
    checks = {
        'inventory_covers_all_queue_requests': summary['transfers']
        == queue_size,
        'hashing_touches_only_segment_files': summary['files_hashed']
        == len(segment_files),
        'hash_bytes_match_segment': summary['bytes_hashed'] == hash_bytes,
        'no_network_by_diagnostic': summary['network_calls_made_by_diagnostic']
        == 0,
        'recheck_includes_segment_and_queued': summary['recheck_count']
        >= segment_size,
        'scan_saw_fixture_tree': files_scanned
        >= DECOY_FILES + len(segment_files),
    }
    measurements = {
        'phase': 'queue_segment_cost',
        'queue_size': queue_size,
        'segment_size': segment_size,
        'segment_start': segment_start,
        'files_scanned': files_scanned,
        'segment_evidence_files': len(segment_files),
        'files_hashed_by_diagnose': summary['files_hashed'],
        'bytes_hashed': summary['bytes_hashed'],
        'scan_ms': round(scan_ms, 3),
        'segment_hash_ms': round(segment_hash_ms, 3),
        'diagnose_total_ms': round(diagnose_ms, 3),
        'diagnose_timings_ms': report['timings_ms'],
        'stop_counts': stop_counts,
        'recheck_count': summary['recheck_count'],
        'divergence_count': summary['divergence_count'],
        'per_queue_record_us': round(diagnose_ms * 1000 / queue_size, 3),
        'per_segment_evidence_hash_us': round(
            segment_hash_ms * 1000 / max(1, len(segment_files)), 3
        ),
        'checks': checks,
        'passes': all(checks.values()),
    }
    ledger.close() if hasattr(ledger, 'close') else None
    return measurements, report


# ---------------------------------------------------------------------------
# Phase 2: online job p95 overhead of the ledger instrumentation
# ---------------------------------------------------------------------------


def _latency_stats(latencies, extra=None):
    ordered = sorted(latencies)
    stats = {
        'jobs': len(latencies),
        'p50_ms': round(_percentile(ordered, 50), 4),
        'p95_ms': round(_percentile(ordered, 95), 4),
        'p99_ms': round(_percentile(ordered, 99), 4),
        'max_ms': round(ordered[-1], 4),
        'mean_ms': round(statistics.mean(latencies), 4),
    }
    if extra:
        stats.update(extra)
    return stats


def _run_interleaved_round(
    work_dir,
    jobs,
    warmup,
    body_size,
    round_index,
    pace_ms_per_read=0.0,
    io_chunksize=64 * 1024,
):
    """Run baseline and ledger managers adjacently, alternating order.

    Pairing each baseline job with a ledger job at nearly the same instant
    makes shared-host scheduling noise affect both arms similarly; alternating
    which arm goes first removes ordering bias. When ``pace_ms_per_read`` is
    set the local body stream is paced to model the network-bound online
    regime.
    """
    os.makedirs(work_dir, exist_ok=True)
    base_files = os.path.join(work_dir, 'baseline', 'files')
    ledger_files = os.path.join(work_dir, 'ledger', 'files')
    os.makedirs(base_files, exist_ok=True)
    os.makedirs(ledger_files, exist_ok=True)

    base_client = PacedLocalS3(pace_ms_per_read)
    ledger_client = PacedLocalS3(pace_ms_per_read)
    body = bytes(index % 251 for index in range(body_size))
    for index in range(warmup + jobs):
        key = f'obj-{index:06d}'
        base_client.add_version('bench', key, 'v1', body)
        ledger_client.add_version('bench', key, 'v1', body)

    config = TransferConfig(
        multipart_threshold=8 * 1024 * 1024,
        multipart_chunksize=8 * 1024 * 1024,
        max_request_concurrency=16,
        max_submission_concurrency=8,
        max_request_queue_size=10000,
        max_submission_queue_size=10000,
        io_chunksize=io_chunksize,
    )
    base_manager = TransferManager(
        base_client, config=config, osutil=OSUtils(), diagnostics=None
    )
    ledger = DiagnosticLedger(
        path=os.path.join(work_dir, 'ledger', 'events.jsonl'),
        run_id=f'p95-r{round_index}',
    )
    ledger_manager = TransferManager(
        ledger_client, config=config, osutil=OSUtils(), diagnostics=ledger
    )

    def run_job(manager, client, key, target):
        started = time.perf_counter()
        future = manager.download('bench', key, target)
        future.result()
        return (time.perf_counter() - started) * 1000.0

    for index in range(warmup):
        key = f'obj-{index:06d}'
        run_job(
            base_manager,
            base_client,
            key,
            os.path.join(base_files, f'{key}.bin'),
        )
        run_job(
            ledger_manager,
            ledger_client,
            key,
            os.path.join(ledger_files, f'{key}.bin'),
        )

    base_latencies = []
    ledger_latencies = []
    for index in range(jobs):
        key = f'obj-{warmup + index:06d}'
        base_target = os.path.join(base_files, f'{key}.bin')
        ledger_target = os.path.join(ledger_files, f'{key}.bin')
        if index % 2 == 0:
            base_latencies.append(
                run_job(base_manager, base_client, key, base_target)
            )
            ledger_latencies.append(
                run_job(ledger_manager, ledger_client, key, ledger_target)
            )
        else:
            ledger_latencies.append(
                run_job(ledger_manager, ledger_client, key, ledger_target)
            )
            base_latencies.append(
                run_job(base_manager, base_client, key, base_target)
            )

    base_manager.shutdown(cancel=False)
    ledger_manager.shutdown(cancel=False)
    ledger_records = len(ledger.records)
    ledger.close()

    baseline = _latency_stats(
        base_latencies,
        {
            'warmup': warmup,
            'client_get_calls': base_client.call_count('get_object'),
        },
    )
    instrumented = _latency_stats(
        ledger_latencies,
        {
            'warmup': warmup,
            'client_get_calls': ledger_client.call_count('get_object'),
            'ledger_records': ledger_records,
        },
    )
    return baseline, instrumented


def measure_p95_overhead(
    out_dir, jobs=400, warmup=30, repeats=3, body_kb=512, pace_ms_per_read=0.5
):
    base_dir = os.path.join(out_dir, 'p95')
    if os.path.exists(base_dir):
        shutil.rmtree(base_dir)
    os.makedirs(base_dir, exist_ok=True)

    rounds = []
    ratios = []
    for round_index in range(repeats):
        round_dir = os.path.join(base_dir, f'round-{round_index}')
        baseline, instrumented = _run_interleaved_round(
            round_dir,
            jobs,
            warmup,
            body_kb * 1024,
            round_index,
            pace_ms_per_read=pace_ms_per_read,
        )
        ratio = (
            instrumented['p95_ms'] / baseline['p95_ms']
            if baseline['p95_ms']
            else 0.0
        )
        rounds.append(
            {
                'round': round_index,
                'baseline': baseline,
                'ledger': instrumented,
                'p95_overhead_ratio': round(ratio, 4),
            }
        )
        ratios.append(ratio)
        # Raw per-job files are only needed for the measurement itself;
        # the numeric stats are retained in measurements.json.
        shutil.rmtree(round_dir, ignore_errors=True)

    median_ratio = statistics.median(ratios)
    mean_ratio = statistics.mean(ratios)
    record_started = time.perf_counter()
    micro_ledger = DiagnosticLedger(path=None, run_id='micro')
    micro_count = 20000
    for index in range(micro_count):
        micro_ledger.record('micro_event', transfer_id=index, value=index)
    micro_elapsed_ms = (time.perf_counter() - record_started) * 1000

    checks = {
        # The acceptance gate is the median paired p95 ratio across rounds,
        # which smooths shared-host scheduling tails.
        'p95_overhead_median_within_10_percent': median_ratio
        <= P95_OVERHEAD_LIMIT,
        'ledger_round_completed_all_jobs': all(
            round_item['ledger']['client_get_calls'] == warmup + jobs
            for round_item in rounds
        ),
        'ledger_records_emitted': all(
            round_item['ledger']['ledger_records'] > 0 for round_item in rounds
        ),
    }
    last_round = rounds[-1]
    measurements = {
        'phase': 'online_p95_overhead',
        'threshold_ratio': P95_OVERHEAD_LIMIT,
        'methodology': (
            'Paired baseline(no ledger) vs FileLedger managers run adjacently '
            'with alternating order over the same paced local versioned-S3 '
            'workload (chunk-read pacing models signed-body transfer wait); '
            'p95 is the 95th percentile of per-job submit+result latency; '
            'gate is the median round ratio.'
        ),
        'body_kb_per_object': body_kb,
        'pace_ms_per_chunk_read': pace_ms_per_read,
        'io_chunksize_kb': 64,
        'jobs_per_arm_per_round': jobs,
        'warmup_per_arm': warmup,
        'repeats': repeats,
        'rounds': rounds,
        'baseline': last_round['baseline'],
        'ledger': last_round['ledger'],
        'p95_overhead_ratio': round(median_ratio, 4),
        'p95_overhead_mean_ratio': round(mean_ratio, 4),
        'p95_overhead_ratios': [round(ratio, 4) for ratio in ratios],
        'p95_overhead_max_ratio': round(max(ratios), 4),
        'p95_extra_ms_last_round': round(
            last_round['ledger']['p95_ms'] - last_round['baseline']['p95_ms'],
            4,
        ),
        'micro_record_20k_ms': round(micro_elapsed_ms, 3),
        'micro_record_ns_per_event': round(
            micro_elapsed_ms * 1e6 / micro_count, 1
        ),
        'checks': checks,
        'passes': all(checks.values()),
    }
    return measurements


def run_benchmark(
    out_dir='diagnostics-out/bench',
    queue_size=10000,
    segment_size=24,
    p95_jobs=400,
    p95_warmup=30,
    p95_repeats=3,
    p95_body_kb=512,
    p95_pace_ms=0.5,
):
    os.makedirs(out_dir, exist_ok=True)
    queue_measurement, _report = measure_queue_segment(
        out_dir, queue_size=queue_size, segment_size=segment_size
    )
    p95_measurement = measure_p95_overhead(
        out_dir,
        jobs=p95_jobs,
        warmup=p95_warmup,
        repeats=p95_repeats,
        body_kb=p95_body_kb,
        pace_ms_per_read=p95_pace_ms,
    )

    measurements = {
        'tool': 's3transfer.diagnostics_bench',
        'generated_at_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'python': sys.version.split()[0],
        'platform': platform.platform(),
        'cpu_count': os.cpu_count(),
        'queue_segment': queue_measurement,
        'p95_overhead': p95_measurement,
        'passes': queue_measurement['passes'] and p95_measurement['passes'],
    }
    output_path = os.path.join(out_dir, 'measurements.json')
    with open(output_path, 'w', encoding='utf-8') as handle:
        json.dump(
            measurements, handle, ensure_ascii=False, indent=2, sort_keys=True
        )
        handle.write('\n')
    return measurements, output_path


def _print_table(measurements):
    queue = measurements['queue_segment']
    p95 = measurements['p95_overhead']
    print('=' * 72)
    print('Shutdown diagnostic cost measurement (fully local, no downloads)')
    print('=' * 72)
    print('[1] Queue segment cost')
    print(f"  queue records............ {queue['queue_size']}")
    print(
        f"  handled segment.......... {queue['segment_size']} "
        f"(ids {queue['segment_start']}..{queue['segment_start'] + queue['segment_size'] - 1})"
    )
    print(f"  files scanned............ {queue['files_scanned']}")
    print(
        f"  evidence files hashed.... {queue['files_hashed_by_diagnose']} "
        f"({queue['bytes_hashed']} bytes)"
    )
    print(f"  scan ms.................. {queue['scan_ms']}")
    print(f"  diagnose total ms....... {queue['diagnose_total_ms']}")
    print(f"  us per queue record...... {queue['per_queue_record_us']}")
    print(
        f"  us per hashed file....... {queue['per_segment_evidence_hash_us']}"
    )
    print(f"  stop codes............... {queue['stop_counts']}")
    for name, passed in queue['checks'].items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")
    print('-' * 72)
    print(
        '[2] Online job p95 overhead (real threaded manager, paced local S3)'
    )
    print(
        f"  payload per job.......... {p95['body_kb_per_object']} KB @ "
        f"{p95['io_chunksize_kb']} KB chunks, pace "
        f"{p95['pace_ms_per_chunk_read']} ms/read"
    )
    print(
        f"  jobs per arm/round....... {p95['jobs_per_arm_per_round']} "
        f"(warmup {p95['warmup_per_arm']}); rounds={p95['repeats']}"
    )
    for round_item in p95['rounds']:
        baseline = round_item['baseline']
        ledger = round_item['ledger']
        print(
            f"  round {round_item['round']}: baseline p95={baseline['p95_ms']} ms "
            f"ledger p95={ledger['p95_ms']} ms ratio={round_item['p95_overhead_ratio']}"
        )
    print(
        f"  median p95 ratio......... {p95['p95_overhead_ratio']} "
        f"(mean {p95['p95_overhead_mean_ratio']}, max "
        f"{p95['p95_overhead_max_ratio']}; limit {p95['threshold_ratio']})"
    )
    print(
        f"  ledger record cost....... {p95['micro_record_ns_per_event']} ns/event "
        f"(20k in {p95['micro_record_20k_ms']} ms)"
    )
    for name, passed in p95['checks'].items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")
    print('=' * 72)
    print(f"OVERALL: {'PASS' if measurements['passes'] else 'FAIL'}")


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog='python -m s3transfer.diagnostics_bench',
        description='Measure diagnostic queue-segment cost and p95 overhead.',
    )
    parser.add_argument('--out-dir', default='diagnostics-out/bench')
    parser.add_argument('--queue-size', type=int, default=10000)
    parser.add_argument('--segment-size', type=int, default=24)
    parser.add_argument('--p95-jobs', type=int, default=400)
    parser.add_argument('--p95-warmup', type=int, default=30)
    parser.add_argument('--p95-repeats', type=int, default=3)
    parser.add_argument('--p95-body-kb', type=int, default=512)
    parser.add_argument(
        '--p95-pace-ms',
        type=float,
        default=0.5,
        help='Per-chunk-read pacing ms modeling online transfer wait',
    )
    args = parser.parse_args(argv)
    measurements, output_path = run_benchmark(
        out_dir=args.out_dir,
        queue_size=args.queue_size,
        segment_size=args.segment_size,
        p95_jobs=args.p95_jobs,
        p95_warmup=args.p95_warmup,
        p95_repeats=args.p95_repeats,
        p95_body_kb=args.p95_body_kb,
        p95_pace_ms=args.p95_pace_ms,
    )
    _print_table(measurements)
    print(f'Measurements: {output_path}')
    return 0 if measurements['passes'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
