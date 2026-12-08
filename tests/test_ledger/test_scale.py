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

"""Full-year scale verification.

The genuine 200k-event run is marked ``scale`` and excluded from the default
suite because it takes roughly 15-20 seconds and a few hundred MB of RAM. Run
it explicitly with::

    pytest tests/test_ledger -m scale

The non-scale test exercises the same accounting and cost invariants on a
smaller, year-spanning sample so they stay part of every normal test run.
"""

import datetime

import pytest

from cloudevents.ledger import DualLedger, MemoryStorage, Storage
from tests.test_ledger.conftest import BUSINESS_ZONE, make_envelope

YEAR_SECONDS = 365 * 24 * 3600


def _populate_year(ledger: DualLedger, count: int) -> None:
    utc = datetime.timezone.utc
    base = datetime.datetime(2026, 1, 1, tzinfo=utc)
    for index in range(count):
        event_time = base + datetime.timedelta(
            seconds=(index * 157) % YEAR_SECONDS
        )
        ledger.ingest(
            make_envelope(f"evt-{index}", 0, event_time),
            receipt_now=event_time,
        )


def _apply_cross_day_corrections(
    ledger: DualLedger, count: int
) -> int:
    utc = datetime.timezone.utc
    storage = ledger.storage
    storage.reset_access_count()
    for index in range(count):
        event_id = f"evt-{index * 1000}"
        corrected_time = datetime.datetime(2026, 7, 1, 12, 0, tzinfo=utc)
        ledger.ingest(
            make_envelope(event_id, 1, corrected_time),
            receipt_now=datetime.datetime(2026, 12, 1, tzinfo=utc),
        )
    return storage.access_count


def _run_scale_invariants(event_count: int, correction_count: int) -> None:
    source_storage = MemoryStorage()
    ledger = DualLedger(source_storage, business_zone=BUSINESS_ZONE)
    _populate_year(ledger, event_count)

    assert len(ledger.known_event_ids()) == event_count
    initial_report = ledger.audit()
    assert initial_report.consistent is True
    assert initial_report.event_count == event_count

    correction_access = _apply_cross_day_corrections(
        ledger, correction_count
    )

    # Every correction still leaves the original publication in the journal.
    journal = source_storage.iter_journal()
    assert len(journal) == event_count + correction_count
    original = journal[0]
    assert original["seq"] == 0
    assert original["wire"]["wire_time_present"] is True
    corrected_entry = ledger.get_entry("evt-0")
    assert corrected_entry.seq == 1
    assert corrected_entry.business_day == "2026-07-01"

    rebuilt_storage = MemoryStorage()
    rebuilt_storage.reset_access_count()
    rebuilt = ledger.rebuild_into(rebuilt_storage)
    rebuild_access = rebuilt_storage.access_count

    assert rebuilt.audit().consistent is True
    assert ledger.audit().consistent is True
    assert rebuilt.audit().receipt_cells == ledger.audit().receipt_cells
    assert rebuilt.audit().business_cells == ledger.audit().business_cells

    # The published cost claim: a few cross-day corrections touch less than a
    # tenth of the storage work of rebuilding either year table from scratch.
    assert correction_access < rebuild_access / 10


def test_year_scale_invariants_on_sample() -> None:
    _run_scale_invariants(event_count=5_000, correction_count=5)


@pytest.mark.scale
def test_year_scale_two_hundred_thousand_events() -> None:
    _run_scale_invariants(event_count=200_000, correction_count=20)
