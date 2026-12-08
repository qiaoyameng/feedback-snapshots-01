#  Copyright 2018-Present The CloudEvents Authors
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

import datetime
import threading

from cloudevents.ledger import DualLedger, MemoryStorage, StaleRevisionError
from tests.test_ledger.conftest import BUSINESS_ZONE, make_envelope


def test_parallel_queries_never_see_split_cross_day_correction(utc):
    storage = MemoryStorage()
    ledger = DualLedger(storage, business_zone=BUSINESS_ZONE)
    event_id = "evt-parallel"
    ledger.ingest(
        make_envelope(event_id, 0, None),
        receipt_now=datetime.datetime(2026, 3, 7, 16, 30, tzinfo=utc),
    )
    trusted_old = datetime.datetime(2026, 3, 6, 15, 0, tzinfo=utc)
    ledger.ingest(
        make_envelope(event_id, 1, trusted_old),
        receipt_now=datetime.datetime(2026, 3, 9, tzinfo=utc),
    )

    stop = threading.Event()
    violations: list[str] = []

    def reader() -> None:
        # One snapshot must place the event in exactly one of the two cells:
        # the old confirmed cell or the new one, never both or neither.
        while not stop.is_set():
            snapshot = ledger.query_business_days(["2026-03-06", "2026-03-07"])
            in_old = event_id in snapshot["2026-03-06"]
            in_new = event_id in snapshot["2026-03-07"]
            if in_old == in_new:
                violations.append(f"split read: old={in_old} new={in_new}")
            receipt = ledger.query_receipt_days(["2026-03-08"])["2026-03-08"]
            if event_id not in receipt:
                violations.append("receipt history changed under a reader")

    threads = [threading.Thread(target=reader) for _ in range(4)]
    for thread in threads:
        thread.start()

    # Hammer corrections (same id, increasing seqs) while readers run.
    for seq in range(2, 40):
        target_day = "2026-03-06" if seq % 2 == 0 else "2026-03-07"
        hour = 15 if target_day == "2026-03-06" else 12
        business_time = datetime.datetime(2026, 3, 7 if target_day == "2026-03-07" else 6,
                                          hour, 0, tzinfo=utc)
        ledger.ingest(
            make_envelope(event_id, seq, business_time),
            receipt_now=datetime.datetime(2026, 3, 10, tzinfo=utc),
        )

    stop.set()
    for thread in threads:
        thread.join()
    assert violations == []
    assert ledger.audit().consistent is True


def test_out_of_order_revisions_are_rejected_then_duplicates_ignored(utc):
    storage = MemoryStorage()
    ledger = DualLedger(storage, business_zone=BUSINESS_ZONE)
    base = datetime.datetime(2026, 3, 1, tzinfo=utc)
    ledger.ingest(make_envelope("evt-ooo", 0, base), receipt_now=base)
    ledger.ingest(
        make_envelope("evt-ooo", 2, base + datetime.timedelta(days=2)),
        receipt_now=base + datetime.timedelta(days=3),
    )

    # An older revision arrives late: it must not roll the head backwards.
    try:
        ledger.ingest(
            make_envelope("evt-ooo", 1, base + datetime.timedelta(days=1)),
            receipt_now=base + datetime.timedelta(days=4),
        )
        raise AssertionError("expected StaleRevisionError")
    except StaleRevisionError:
        pass

    assert ledger.get_entry("evt-ooo").seq == 2

    # Redelivery of the confirmed head seq is a no-op.
    result = ledger.ingest(
        make_envelope("evt-ooo", 2, base + datetime.timedelta(days=2)),
        receipt_now=base + datetime.timedelta(days=5),
    )
    assert result.duplicated is True
    assert ledger.get_entry("evt-ooo").seq == 2
    assert ledger.audit().consistent is True


def test_two_ledgers_are_independently_queryable_under_concurrent_load(utc):
    storage = MemoryStorage()
    ledger = DualLedger(storage, business_zone=BUSINESS_ZONE)
    errors: list[Exception] = []

    def writer() -> None:
        try:
            for index in range(200):
                event_id = f"evt-w{index}"
                ledger.ingest(
                    make_envelope(event_id, 0, None),
                    receipt_now=datetime.datetime(2026, 3, 7, 16, 30, tzinfo=utc),
                )
        except Exception as exc:  # pragma: no cover - surfaced via assertions
            errors.append(exc)

    def receipt_reader() -> None:
        try:
            for _ in range(200):
                assert isinstance(
                    ledger.query_receipt_day("2026-03-08"), frozenset
                )
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def business_reader() -> None:
        try:
            for _ in range(200):
                assert isinstance(ledger.query_evidence_pending(), frozenset)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [
        threading.Thread(target=writer),
        threading.Thread(target=receipt_reader),
        threading.Thread(target=business_reader),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(ledger.query_receipt_day("2026-03-08")) == 200
    assert len(ledger.query_evidence_pending()) == 200
    assert ledger.audit().consistent is True
