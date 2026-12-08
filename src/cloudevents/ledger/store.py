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

"""Storage primitives behind the dual ledger.

The ledger logic only depends on this small interface: key/value state for the
confirmed revision head, per-day cell membership, an append-only journal, and a
single lock taken for the whole revision transaction. Two implementations are
provided:

* :class:`MemoryStorage` for tests and embedders without persistence needs;
* :class:`ShelveStorage` for a real on-disk backend that survives process
  restarts, which is what the crash-recovery tests reopen.

Every primitive call increments :attr:`Storage.access_count`, giving a public,
backend-independent measure of storage work used in the scale test.
"""

from __future__ import annotations

import os
import shelve
import threading
from abc import ABC, abstractmethod
from typing import Any, Optional


class InjectedCrash(RuntimeError):
    """Raised at a configured transaction phase to simulate a mid-flight stop."""


class Storage(ABC):
    """Key/value + journal contract used by :class:`DualLedger`."""

    RECEIPT_LEDGER = "receipt"
    BUSINESS_LEDGER = "business"

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._access_count = 0
        self._crash_phase: Optional[str] = None

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    @property
    def access_count(self) -> int:
        return self._access_count

    def reset_access_count(self) -> None:
        self._access_count = 0

    def arm_crash(self, phase: Optional[str]) -> None:
        """Arm a one-shot crash at ``phase``; ``None`` disables it."""
        self._crash_phase = phase

    def crash_now(self, phase: str) -> None:
        if self._crash_phase == phase:
            self._crash_phase = None
            raise InjectedCrash(f"Injected crash at phase {phase!r}")

    @abstractmethod
    def get_state(self, event_id: str) -> Optional[dict[str, Any]]:
        """Return the confirmed head state for ``event_id`` or ``None``."""

    @abstractmethod
    def put_state(self, record: dict[str, Any]) -> None:
        """Write the confirmed head state for an event id."""

    @abstractmethod
    def get_cell(self, ledger: str, day: Optional[str]) -> frozenset[str]:
        """Return the event ids currently held in one ledger cell."""

    @abstractmethod
    def iter_cells(self, ledger: str) -> dict[Optional[str], frozenset[str]]:
        """Return every stored cell of one ledger, keyed by its day (or None)."""

    @abstractmethod
    def add_cell_member(self, ledger: str, day: Optional[str], event_id: str) -> None:
        """Add one event id to a ledger cell (no-op when already present)."""

    @abstractmethod
    def remove_cell_member(
        self, ledger: str, day: Optional[str], event_id: str
    ) -> None:
        """Remove one event id from a ledger cell (no-op when absent)."""

    @abstractmethod
    def append_journal(self, record: dict[str, Any]) -> int:
        """Durably append a revision record and return its journal index."""

    @abstractmethod
    def get_journal_record(self, index: int) -> dict[str, Any]:
        """Return one journal record by its append index."""

    @abstractmethod
    def iter_journal(self) -> list[dict[str, Any]]:
        """Return all journal records in append order."""

    @abstractmethod
    def close(self) -> None:
        """Release backend resources."""


class MemoryStorage(Storage):
    """Process-local backend; state survives a simulated crash within a process."""

    def __init__(self) -> None:
        super().__init__()
        self._states: dict[str, dict[str, Any]] = {}
        self._cells: dict[tuple[str, Optional[str]], set[str]] = {}
        self._journal: list[dict[str, Any]] = []

    def get_state(self, event_id: str) -> Optional[dict[str, Any]]:
        self._access_count += 1
        record = self._states.get(event_id)
        return None if record is None else dict(record)

    def put_state(self, record: dict[str, Any]) -> None:
        self._access_count += 1
        self._states[record["event_id"]] = dict(record)

    def get_cell(self, ledger: str, day: Optional[str]) -> frozenset[str]:
        self._access_count += 1
        return frozenset(self._cells.get((ledger, day), set()))

    def iter_cells(self, ledger: str) -> dict[Optional[str], frozenset[str]]:
        self._access_count += 1
        return {
            day: frozenset(members)
            for (cell_ledger, day), members in self._cells.items()
            if cell_ledger == ledger and members
        }

    def add_cell_member(self, ledger: str, day: Optional[str], event_id: str) -> None:
        self._access_count += 1
        self._cells.setdefault((ledger, day), set()).add(event_id)

    def remove_cell_member(
        self, ledger: str, day: Optional[str], event_id: str
    ) -> None:
        self._access_count += 1
        bucket = self._cells.get((ledger, day))
        if bucket is not None:
            bucket.discard(event_id)

    def append_journal(self, record: dict[str, Any]) -> int:
        self._access_count += 1
        self._journal.append(dict(record))
        return len(self._journal) - 1

    def get_journal_record(self, index: int) -> dict[str, Any]:
        self._access_count += 1
        return dict(self._journal[index])

    def iter_journal(self) -> list[dict[str, Any]]:
        self._access_count += 1
        return [dict(record) for record in self._journal]

    def close(self) -> None:
        return None


class ShelveStorage(Storage):
    """On-disk ``shelve`` backend that reopens after a real process interruption.

    Each mutating primitive is written through and synced immediately, so a
    crash between phases leaves the file in a recoverable partial state.
    """

    _STATE_PREFIX = "state:"
    _CELL_PREFIX = "cell:"
    _JOURNAL_KEY = "journal"

    def __init__(self, path: str) -> None:
        super().__init__()
        self._path = path
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        self._db = shelve.open(path, writeback=False)
        if self._JOURNAL_KEY not in self._db:
            self._db[self._JOURNAL_KEY] = []

    @classmethod
    def reopen(cls, path: str) -> "ShelveStorage":
        return cls(path)

    def _state_key(self, event_id: str) -> str:
        return f"{self._STATE_PREFIX}{event_id}"

    def _cell_key(self, ledger: str, day: Optional[str]) -> str:
        return f"{self._CELL_PREFIX}{ledger}:{day}"

    def get_state(self, event_id: str) -> Optional[dict[str, Any]]:
        self._access_count += 1
        record = self._db.get(self._state_key(event_id))
        return None if record is None else dict(record)

    def put_state(self, record: dict[str, Any]) -> None:
        self._access_count += 1
        self._db[self._state_key(record["event_id"])] = dict(record)
        self._db.sync()

    def get_cell(self, ledger: str, day: Optional[str]) -> frozenset[str]:
        self._access_count += 1
        members = self._db.get(self._cell_key(ledger, day), frozenset())
        return frozenset(members)

    def iter_cells(self, ledger: str) -> dict[Optional[str], frozenset[str]]:
        self._access_count += 1
        prefix = f"{self._CELL_PREFIX}{ledger}:"
        cells: dict[Optional[str], frozenset[str]] = {}
        for key in self._db.keys():
            if not key.startswith(prefix):
                continue
            members = frozenset(self._db[key])
            if not members:
                continue
            day_token = key[len(prefix):]
            day: Optional[str] = None if day_token == "None" else day_token
            cells[day] = members
        return cells

    def add_cell_member(self, ledger: str, day: Optional[str], event_id: str) -> None:
        self._access_count += 1
        key = self._cell_key(ledger, day)
        members = set(self._db.get(key, frozenset()))
        members.add(event_id)
        self._db[key] = frozenset(members)
        self._db.sync()

    def remove_cell_member(
        self, ledger: str, day: Optional[str], event_id: str
    ) -> None:
        self._access_count += 1
        key = self._cell_key(ledger, day)
        members = set(self._db.get(key, frozenset()))
        members.discard(event_id)
        self._db[key] = frozenset(members)
        self._db.sync()

    def append_journal(self, record: dict[str, Any]) -> int:
        self._access_count += 1
        journal = list(self._db[self._JOURNAL_KEY])
        journal.append(dict(record))
        self._db[self._JOURNAL_KEY] = journal
        self._db.sync()
        return len(journal) - 1

    def get_journal_record(self, index: int) -> dict[str, Any]:
        self._access_count += 1
        return dict(self._db[self._JOURNAL_KEY][index])

    def iter_journal(self) -> list[dict[str, Any]]:
        self._access_count += 1
        return [dict(record) for record in self._db[self._JOURNAL_KEY]]

    def close(self) -> None:
        self._db.close()
