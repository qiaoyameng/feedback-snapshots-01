"""Value objects and hashing helpers for the night-shift workflow."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any
from typing import Dict
from typing import List
from typing import Optional


TRIGGER_SCHEDULED = 'scheduled'
TRIGGER_MANUAL = 'manual'
TRIGGERS = (TRIGGER_SCHEDULED, TRIGGER_MANUAL)


class EditionUnreadable(Exception):
    """Raised when an area's edition artifact is not yet readable."""

RUN_STARTED = 'started'
RUN_BLOCKED = 'blocked'
RUN_PUBLISHED = 'published'
RUN_REUSED = 'reused'
RUN_CONFLICT = 'conflict'
RUN_TERMINAL = (RUN_PUBLISHED, RUN_REUSED, RUN_CONFLICT)

SUBJOB_VERIFIED = 'verified'
SUBJOB_UNREADABLE = 'unreadable'
SUBJOB_INCOMPLETE = 'incomplete'
SUBJOB_MISMATCH = 'mismatch'

RECEIPT_SUBJOB = 'subjob'
RECEIPT_SUBJOB_REUSED = 'subjob_reused'
RECEIPT_PUBLISHED = 'published'
RECEIPT_REUSED = 'reused'
RECEIPT_BLOCKED = 'blocked'
RECEIPT_CONFLICT = 'conflict'


def canonical_json(value: Any) -> str:
    """Stable JSON used for fingerprints and durable payloads."""
    return json.dumps(value, sort_keys=True, separators=(',', ':'),
                      ensure_ascii=False, default=str)


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode('utf8')).hexdigest()


def fingerprint_records(records: List[Dict[str, Any]]) -> str:
    return sha256_text(canonical_json(records))


def fingerprint_publication(parent_edition_id: str, day: str,
                            slots: Dict[str, Dict[str, Any]]) -> str:
    material = {
        'day': day,
        'parent_edition_id': parent_edition_id,
        'slots': {
            area: {
                'edition_id': info['edition_id'],
                'input_fingerprint': info['input_fingerprint'],
                'subjob_sha256': info['sha256'],
                'record_count': info['record_count'],
            }
            for area, info in sorted(slots.items())
        },
    }
    return sha256_text(canonical_json(material))


@dataclass(frozen=True)
class Edition:
    edition_id: str
    day: str
    area: str
    input_fingerprint: str
    records: Optional[List[Dict[str, Any]]]
    complete: bool
    note: str
    created_at: str

    @property
    def readable(self) -> bool:
        return self.records is not None

    def to_dict(self) -> Dict[str, Any]:
        return {
            'edition_id': self.edition_id,
            'day': self.day,
            'area': self.area,
            'input_fingerprint': self.input_fingerprint,
            'complete': self.complete,
            'readable': self.readable,
            'record_count': len(self.records or ()),
            'note': self.note,
            'created_at': self.created_at,
        }


@dataclass(frozen=True)
class EditionSlot:
    area: str
    edition_id: str
    input_fingerprint: str
    required: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            'area': self.area,
            'edition_id': self.edition_id,
            'input_fingerprint': self.input_fingerprint,
            'required': self.required,
        }


@dataclass(frozen=True)
class ParentEdition:
    parent_edition_id: str
    day: str
    label: str
    note: str
    slots: Dict[str, EditionSlot]
    created_at: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            'parent_edition_id': self.parent_edition_id,
            'day': self.day,
            'label': self.label,
            'note': self.note,
            'slots': {area: slot.to_dict()
                      for area, slot in sorted(self.slots.items())},
            'created_at': self.created_at,
        }


@dataclass(frozen=True)
class TriggerRun:
    run_id: str
    day: str
    parent_edition_id: str
    trigger: str
    status: str
    note: str
    created_at: str
    updated_at: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            'run_id': self.run_id,
            'day': self.day,
            'parent_edition_id': self.parent_edition_id,
            'trigger': self.trigger,
            'status': self.status,
            'note': self.note,
            'created_at': self.created_at,
            'updated_at': self.updated_at,
        }


@dataclass(frozen=True)
class Subjob:
    subjob_id: str
    day: str
    area: str
    edition_id: str
    input_fingerprint: str
    status: str
    records: Optional[List[Dict[str, Any]]]
    sha256: Optional[str]
    record_count: Optional[int]
    complete: bool
    fetched_by_run: str
    fetched_at: str
    last_error: Optional[str] = None

    @property
    def verified(self) -> bool:
        return (self.status == SUBJOB_VERIFIED and self.complete and
                self.sha256 is not None)

    def to_dict(self) -> Dict[str, Any]:
        return {
            'subjob_id': self.subjob_id,
            'day': self.day,
            'area': self.area,
            'edition_id': self.edition_id,
            'input_fingerprint': self.input_fingerprint,
            'status': self.status,
            'sha256': self.sha256,
            'record_count': self.record_count,
            'complete': self.complete,
            'fetched_by_run': self.fetched_by_run,
            'fetched_at': self.fetched_at,
            'last_error': self.last_error,
        }


@dataclass(frozen=True)
class Publication:
    publication_id: str
    day: str
    parent_edition_id: str
    fingerprint: str
    slots: Dict[str, Dict[str, Any]]
    payload: Dict[str, Any]
    published_at: str
    published_by_run: str
    published_by_trigger: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            'publication_id': self.publication_id,
            'day': self.day,
            'parent_edition_id': self.parent_edition_id,
            'fingerprint': self.fingerprint,
            'slots': self.slots,
            'payload': self.payload,
            'published_at': self.published_at,
            'published_by_run': self.published_by_run,
            'published_by_trigger': self.published_by_trigger,
        }
