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

import pytest

from cloudevents.ledger import (
    DualLedger,
    MemoryStorage,
    ShelveStorage,
)
from cloudevents.ledger.ledger import (
    PHASE_CELLS_UPDATED,
    PHASE_COMMITTED,
    PHASE_JOURNAL_APPENDED,
    PHASE_PENDING_WRITTEN,
)
from cloudevents.ledger.store import InjectedCrash
from tests.test_ledger.conftest import BUSINESS_ZONE, make_envelope

ALL_PHASES = [
    PHASE_JOURNAL_APPENDED,
    PHASE_PENDING_WRITTEN,
    PHASE_CELLS_UPDATED,
    PHASE_COMMITTED,
]


def _cross_day_correction(ledger: DualLedger, utc: datetime.timezone) -> None:
    ledger.ingest(
        make_envelope("evt-crash", 0, None),
        receipt_now=datetime.datetime(2026, 3, 7, 16, 30, tzinfo=utc),
    )
    trusted = datetime.datetime(2026, 3, 6, 15, 0, tzinfo=utc)
    ledger.ingest(
        make_envelope("evt-crash", 1, trusted),
        receipt_now=datetime.datetime(2026, 3, 9, 9, 0, tzinfo=utc),
    )


def _assert_post_recovery_state(ledger: DualLedger) -> None:
    entry = ledger.get_entry("evt-crash")
    assert entry is not None
    assert entry.seq == 2
    assert entry.business_day == "2026-03-07"
    # The two affected business cells resolved together, no double counting.
    assert ledger.query_business_day("2026-03-07") == frozenset({"evt-crash"})
    assert ledger.query_business_day("2026-03-06") == frozenset()
    assert ledger.query_evidence_pending() == frozenset()
    # Receipt history untouched by both the correction and the crash.
    assert ledger.query_receipt_day("2026-03-08") == frozenset({"evt-crash"})
    report = ledger.audit()
    assert report.consistent is True, report.mismatches


@pytest.mark.parametrize("phase", ALL_PHASES)
def test_crash_during_correction_recovers_in_memory(phase, utc):
    storage = MemoryStorage()
    ledger = DualLedger(storage, business_zone=BUSINESS_ZONE)
    _cross_day_correction(ledger, utc)

    storage.arm_crash(phase)
    # 12:00 UTC is 20:00 +08:00 the same local day, moving 03-06 -> 03-07.
    second_correction_time = datetime.datetime(2026, 3, 7, 12, 0, tzinfo=utc)
    with pytest.raises(InjectedCrash):
        ledger.ingest(
            make_envelope("evt-crash", 2, second_correction_time),
            receipt_now=datetime.datetime(2026, 3, 10, 9, 0, tzinfo=utc),
        )

    # Recovery is idempotent: one roll-forward for every pre-commit phase.
    expected_repaired = 0 if phase == PHASE_COMMITTED else 1
    assert ledger.recover() == expected_repaired
    assert ledger.recover() == 0
    _assert_post_recovery_state(ledger)


@pytest.mark.parametrize("phase", ALL_PHASES)
def test_crash_during_correction_recovers_after_disk_reopen(phase, utc, tmp_path):
    db_path = str(tmp_path / "ledger.shelve")
    storage = ShelveStorage(db_path)
    ledger = DualLedger(storage, business_zone=BUSINESS_ZONE)
    _cross_day_correction(ledger, utc)
    storage.arm_crash(phase)
    second_correction_time = datetime.datetime(2026, 3, 7, 12, 0, tzinfo=utc)
    with pytest.raises(InjectedCrash):
        ledger.ingest(
            make_envelope("evt-crash", 2, second_correction_time),
            receipt_now=datetime.datetime(2026, 3, 10, 9, 0, tzinfo=utc),
        )
    storage.close()

    # Simulate a real restart: a brand new storage handle and ledger instance.
    reopened_storage = ShelveStorage.reopen(db_path)
    reopened_ledger = DualLedger(reopened_storage, business_zone=BUSINESS_ZONE)
    expected_repaired = 0 if phase == PHASE_COMMITTED else 1
    assert reopened_ledger.recover() == expected_repaired
    _assert_post_recovery_state(reopened_ledger)
    reopened_storage.close()


@pytest.mark.parametrize("phase", ALL_PHASES)
def test_crash_during_original_publication_recovers(phase, utc, tmp_path):
    db_path = str(tmp_path / "original.shelve")
    storage = ShelveStorage(db_path)
    ledger = DualLedger(storage, business_zone=BUSINESS_ZONE)
    storage.arm_crash(phase)
    with pytest.raises(InjectedCrash):
        ledger.ingest(
            make_envelope("evt-new", 0, None),
            receipt_now=datetime.datetime(2026, 3, 7, 16, 30, tzinfo=utc),
        )
    storage.close()

    reopened = ShelveStorage.reopen(db_path)
    recovered_ledger = DualLedger(reopened, business_zone=BUSINESS_ZONE)
    repaired = recovered_ledger.recover()
    assert repaired == (0 if phase == PHASE_COMMITTED else 1)

    assert recovered_ledger.get_entry("evt-new") is not None
    assert recovered_ledger.query_receipt_day("2026-03-08") == frozenset(
        {"evt-new"}
    )
    assert recovered_ledger.query_evidence_pending() == frozenset({"evt-new"})
    assert recovered_ledger.audit().consistent is True
    reopened.close()


def test_recovered_ledger_accepts_further_revisions(utc, tmp_path):
    db_path = str(tmp_path / "continue.shelve")
    storage = ShelveStorage(db_path)
    ledger = DualLedger(storage, business_zone=BUSINESS_ZONE)
    storage.arm_crash(PHASE_CELLS_UPDATED)
    with pytest.raises(InjectedCrash):
        ledger.ingest(
            make_envelope("evt-cont", 0, None),
            receipt_now=datetime.datetime(2026, 3, 7, 16, 30, tzinfo=utc),
        )
    storage.close()

    reopened = ShelveStorage.reopen(db_path)
    recovered = DualLedger(reopened, business_zone=BUSINESS_ZONE)
    recovered.recover()
    trusted = datetime.datetime(2026, 3, 5, 10, 0, tzinfo=utc)
    result = recovered.ingest(
        make_envelope("evt-cont", 1, trusted),
        receipt_now=datetime.datetime(2026, 3, 11, 8, 0, tzinfo=utc),
    )
    assert result.applied is True
    assert result.entry.seq == 1
    assert recovered.audit().consistent is True
    reopened.close()


@pytest.mark.parametrize("phase", ALL_PHASES)
def test_late_original_after_crash_recovers_receipt_anchor(phase, utc, tmp_path):
    db_path = str(tmp_path / "late-original.shelve")
    storage = ShelveStorage(db_path)
    ledger = DualLedger(storage, business_zone=BUSINESS_ZONE)
    # Correction physically arrives first and becomes the business head.
    ledger.ingest(
        make_envelope("evt-late", 2, datetime.datetime(2026, 3, 6, 15, 0, tzinfo=utc)),
        receipt_now=datetime.datetime(2026, 3, 7, 10, 0, tzinfo=utc),
    )
    # The late original publication crashes mid-anchor.
    storage.arm_crash(phase)
    with pytest.raises(InjectedCrash):
        ledger.ingest(
            make_envelope("evt-late", 0, None),
            receipt_now=datetime.datetime(2026, 3, 7, 16, 30, tzinfo=utc),
        )
    storage.close()

    reopened = ShelveStorage.reopen(db_path)
    recovered = DualLedger(reopened, business_zone=BUSINESS_ZONE)
    repaired = recovered.recover()
    assert repaired == (0 if phase == PHASE_COMMITTED else 1)

    entry = recovered.get_entry("evt-late")
    assert entry.seq == 2
    assert entry.business_day == "2026-03-06"
    assert entry.receipt_day == "2026-03-08"
    assert recovered.query_receipt_day("2026-03-08") == frozenset({"evt-late"})
    assert recovered.query_business_day("2026-03-06") == frozenset({"evt-late"})
    assert recovered.recover() == 0
    assert recovered.audit().consistent is True
    reopened.close()
