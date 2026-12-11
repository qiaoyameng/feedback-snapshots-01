"""Durable night-shift publication workflow.

The service is deliberately synchronous and side-effect free with respect to
Huey: :mod:`nightshift.tasks` supplies the task wrappers.  This makes the
exactly-once and restart behaviour testable directly against the ledger, and
lets a consumer process share one ledger with an operator CLI.

Key rules implemented here:

* Each area's subjob is attempted independently.  A subjob is reused only when
  an earlier verification covers the *same* edition and *same* input
  fingerprint and the records are present and complete.
* An unreadable edition only blocks the parent table.  It never removes or
  rewrites a previously published report, and it never blocks another area.
* The parent table is committed through a single transactional insert.  Both
  triggers may reach the commit point and both receive a receipt, but only one
  publication exists for the day.
* Every run records its trigger, the sub-artifacts it adopted and whether the
  parent table it reports was published by that run or reused.
"""

from __future__ import annotations

from typing import Any
from typing import Callable
from typing import Dict
from typing import Iterable
from typing import List
from typing import Optional

from nightshift.model import Edition
from nightshift.model import EditionSlot
from nightshift.model import EditionUnreadable
from nightshift.model import ParentEdition
from nightshift.model import Publication
from nightshift.model import RECEIPT_BLOCKED
from nightshift.model import RECEIPT_CONFLICT
from nightshift.model import RECEIPT_PUBLISHED
from nightshift.model import RECEIPT_REUSED
from nightshift.model import RECEIPT_SUBJOB
from nightshift.model import RECEIPT_SUBJOB_REUSED
from nightshift.model import RUN_BLOCKED
from nightshift.model import RUN_CONFLICT
from nightshift.model import RUN_PUBLISHED
from nightshift.model import RUN_REUSED
from nightshift.model import SUBJOB_INCOMPLETE
from nightshift.model import SUBJOB_MISMATCH
from nightshift.model import SUBJOB_UNREADABLE
from nightshift.model import SUBJOB_VERIFIED
from nightshift.model import Subjob
from nightshift.model import TriggerRun
from nightshift.model import fingerprint_publication
from nightshift.model import fingerprint_records
from nightshift.store import NightshiftStore


Reader = Callable[[Edition], List[Dict[str, Any]]]


def _default_reader(edition: Edition) -> List[Dict[str, Any]]:
    if not edition.readable:
        raise EditionUnreadable('edition %s has no readable artifact' %
                                edition.edition_id)
    return [dict(record) for record in edition.records]


def _normalize_records(records: Iterable[Dict[str, Any]]
                       ) -> List[Dict[str, Any]]:
    out = []
    for record in records:
        if not isinstance(record, dict):
            raise TypeError('each record must be a dict, got %r' % (record,))
        out.append(dict(record))
    return out


class AreaResult(object):
    """Outcome of one area's subjob inside one trigger run."""

    def __init__(self, area: str, subjob: Subjob, reused: bool,
                 receipt_id: str):
        self.area = area
        self.subjob = subjob
        self.reused = reused
        self.receipt_id = receipt_id

    @property
    def ok(self) -> bool:
        return self.subjob.verified

    @property
    def reason(self) -> Optional[str]:
        if self.subjob.status == SUBJOB_UNREADABLE:
            return 'unreadable'
        if self.subjob.status == SUBJOB_INCOMPLETE:
            return 'incomplete'
        if self.subjob.status == SUBJOB_MISMATCH:
            return 'mismatch'
        return None

    def to_dict(self) -> Dict[str, Any]:
        return {
            'area': self.area,
            'receipt_id': self.receipt_id,
            'reused': self.reused,
            'ok': self.ok,
            'reason': self.reason,
            'subjob': self.subjob.to_dict(),
        }


class RunResult(object):
    """A trigger's complete view of one night-shift attempt."""

    def __init__(self, run: TriggerRun, areas: Dict[str, AreaResult],
                 publish_receipt: Dict[str, Any]):
        self.run = run
        self.areas = areas
        self.publish_receipt = publish_receipt

    @property
    def publication(self) -> Optional[Publication]:
        raw = self.publish_receipt.get('publication')
        if raw is None:
            return None
        return Publication(
            publication_id=raw['publication_id'],
            day=raw['day'],
            parent_edition_id=raw['parent_edition_id'],
            fingerprint=raw['fingerprint'],
            slots=raw['slots'],
            payload=raw['payload'],
            published_at=raw['published_at'],
            published_by_run=raw['published_by_run'],
            published_by_trigger=raw['published_by_trigger'])

    @property
    def published(self) -> bool:
        return self.publish_receipt['kind'] == RECEIPT_PUBLISHED

    @property
    def reused(self) -> bool:
        return self.publish_receipt['kind'] == RECEIPT_REUSED

    @property
    def blocked(self) -> bool:
        return self.publish_receipt['kind'] == RECEIPT_BLOCKED

    @property
    def missing_areas(self) -> List[str]:
        return list(self.publish_receipt.get('missing_areas') or ())

    def to_dict(self) -> Dict[str, Any]:
        return {
            'run': self.run.to_dict(),
            'areas': {area: result.to_dict()
                      for area, result in sorted(self.areas.items())},
            'publish_receipt': self.publish_receipt,
            'published': self.published,
            'reused': self.reused,
            'blocked': self.blocked,
            'missing_areas': self.missing_areas,
        }


class NightshiftService(object):

    def __init__(self, store: NightshiftStore,
                 readers: Optional[Dict[str, Reader]] = None):
        self.store = store
        self.readers = dict(readers or {})

    # -- setup helpers -------------------------------------------------------

    def register_edition(self, edition_id: str, day: str, area: str,
                         input_fingerprint: str,
                         records: Optional[Iterable[Dict[str, Any]]],
                         complete: bool = True, note: str = '') -> Edition:
        return self.store.define_edition(
            edition_id, day, area, input_fingerprint, records, complete, note)

    def define_parent(self, parent_edition_id: str, day: str, label: str,
                      slots: Iterable[EditionSlot], note: str = ''
                      ) -> ParentEdition:
        return self.store.define_parent_edition(
            parent_edition_id, day, label, slots, note)

    def set_reader(self, area: str, reader: Optional[Reader]) -> None:
        if reader is None:
            self.readers.pop(area, None)
        else:
            self.readers[area] = reader

    # -- subjobs -------------------------------------------------------------

    def _reader_for(self, area: str) -> Reader:
        return self.readers.get(area, _default_reader)

    def ensure_subjob(self, parent: ParentEdition, area: str, run_id: str,
                      reader: Optional[Reader] = None) -> AreaResult:
        slot = parent.slots[area]
        edition = self.store.get_edition(slot.edition_id)
        if edition is None:
            raise KeyError('unknown edition %r for area %r' %
                           (slot.edition_id, area))

        # Reuse only an exact match: same edition, same input fingerprint and
        # a complete verified record set.  A partial or mismatched previous
        # attempt is never adopted.
        existing = self.store.find_verified_subjob(
            parent.day, area, edition.edition_id,
            edition.input_fingerprint)
        if existing is not None:
            receipt_id = self.store.record_subjob_receipt(
                run_id, area, existing, RECEIPT_SUBJOB_REUSED, reused=True,
                reader_called=False,
                detail={'reason': 'verified_result_for_same_input'})
            return AreaResult(area, existing, True, receipt_id)

        read_fn = reader or self._reader_for(area)
        try:
            records = _normalize_records(read_fn(edition))
        except EditionUnreadable as exc:
            subjob = self.store.create_subjob(
                parent.day, area, edition.edition_id,
                edition.input_fingerprint, SUBJOB_UNREADABLE, None, None, None,
                False, run_id, last_error=str(exc))
            receipt_id = self.store.record_subjob_receipt(
                run_id, area, subjob, RECEIPT_SUBJOB, reused=False,
                reader_called=True,
                detail={'reason': 'unreadable_artifact'})
            return AreaResult(area, subjob, False, receipt_id)
        except Exception as exc:
            subjob = self.store.create_subjob(
                parent.day, area, edition.edition_id,
                edition.input_fingerprint, SUBJOB_UNREADABLE, None, None, None,
                False, run_id, last_error=repr(exc))
            receipt_id = self.store.record_subjob_receipt(
                run_id, area, subjob, RECEIPT_SUBJOB, reused=False,
                reader_called=True,
                detail={'reason': 'reader_error'})
            return AreaResult(area, subjob, False, receipt_id)

        records_fingerprint = fingerprint_records(records)
        if not edition.complete:
            subjob = self.store.create_subjob(
                parent.day, area, edition.edition_id,
                edition.input_fingerprint, SUBJOB_INCOMPLETE, records,
                records_fingerprint, len(records), False, run_id,
                last_error='edition is incomplete')
            receipt_id = self.store.record_subjob_receipt(
                run_id, area, subjob, RECEIPT_SUBJOB, reused=False,
                reader_called=True,
                detail={'reason': 'incomplete_edition'})
            return AreaResult(area, subjob, False, receipt_id)

        expected = edition.records
        if expected is not None:
            expected_fingerprint = fingerprint_records(
                _normalize_records(expected))
            if expected_fingerprint != records_fingerprint:
                subjob = self.store.create_subjob(
                    parent.day, area, edition.edition_id,
                    edition.input_fingerprint, SUBJOB_MISMATCH, records,
                    records_fingerprint, len(records), True, run_id,
                    last_error='records do not match the edition')
                receipt_id = self.store.record_subjob_receipt(
                    run_id, area, subjob, RECEIPT_SUBJOB, reused=False,
                    reader_called=True,
                    detail={'reason': 'record_mismatch',
                            'expected': expected_fingerprint,
                            'observed': records_fingerprint})
                return AreaResult(area, subjob, False, receipt_id)

        subjob = self.store.create_subjob(
            parent.day, area, edition.edition_id, edition.input_fingerprint,
            SUBJOB_VERIFIED, records, records_fingerprint, len(records), True,
            run_id)
        receipt_id = self.store.record_subjob_receipt(
            run_id, area, subjob, RECEIPT_SUBJOB, reused=False,
            reader_called=True,
            detail={'reason': 'fetched_from_edition'})
        return AreaResult(area, subjob, False, receipt_id)

    # -- the full trigger ----------------------------------------------------

    def execute(self, day: str, trigger: str,
                parent_edition_id: Optional[str] = None,
                readers: Optional[Dict[str, Reader]] = None,
                run_id: Optional[str] = None,
                note: str = '') -> RunResult:
        parent = self._resolve_parent(day, parent_edition_id)
        effective_readers = dict(self.readers)
        if readers:
            effective_readers.update(readers)

        run = self.store.start_run(day, parent.parent_edition_id, trigger,
                                   run_id=run_id, note=note)
        self.store.emit('run_validated', day, run.run_id,
                        parent_edition_id=parent.parent_edition_id,
                        trigger=trigger,
                        areas=sorted(parent.slots))

        area_results = {}
        for area in parent.slots:
            area_results[area] = self.ensure_subjob(
                parent, area, run.run_id, reader=effective_readers.get(area))

        accepted = {area: result for area, result in area_results.items()
                    if result.ok}
        rejected = {area: result for area, result in area_results.items()
                    if not result.ok}
        self.store.emit('subjobs_resolved', day, run.run_id,
                        accepted=sorted(accepted),
                        rejected={area: result.reason
                                  for area, result in sorted(rejected.items())})

        if rejected:
            missing = sorted(rejected)
            status = RUN_BLOCKED
            self.store.set_run_status(
                run.run_id, status,
                note='blocked by: %s' % ', '.join(
                    '%s(%s)' % (area, rejected[area].reason)
                    for area in missing))
            receipt_id = self.store.record_publish_receipt(
                run.run_id, RECEIPT_BLOCKED, None, status,
                missing_areas=missing,
                detail={
                    'reasons': {area: rejected[area].reason
                                for area in missing},
                    'adopted_areas': sorted(accepted),
                })
            run = self.store.get_run(run.run_id)
            return RunResult(run, area_results,
                             self._publish_receipt(run.run_id, receipt_id))

        slots = {}
        for area in sorted(accepted):
            subjob = accepted[area].subjob
            slots[area] = {
                'area': area,
                'edition_id': subjob.edition_id,
                'input_fingerprint': subjob.input_fingerprint,
                'subjob_id': subjob.subjob_id,
                'sha256': subjob.sha256,
                'record_count': subjob.record_count,
                'records': subjob.records,
            }

        fingerprint = fingerprint_publication(
            parent.parent_edition_id, day, slots)
        payload = self._build_payload(parent, day, slots, fingerprint)
        publication = self.store.commit_publication(
            day, parent.parent_edition_id, fingerprint, slots, payload,
            run.run_id, trigger)

        if publication is not None:
            self.store.set_run_status(run.run_id, RUN_PUBLISHED,
                                      note='published %s' %
                                      publication.publication_id)
            kind = RECEIPT_PUBLISHED
        else:
            publication = self.store.publication_for(
                day, parent.parent_edition_id)
            if publication is None:
                raise RuntimeError('publication race lost but no published '
                                   'table found')
            if publication.fingerprint != fingerprint:
                self.store.set_run_status(
                    run.run_id, RUN_CONFLICT,
                    note='a different parent table was already published')
                receipt_id = self.store.record_publish_receipt(
                    run.run_id, RECEIPT_CONFLICT, publication, RUN_CONFLICT,
                    detail={'observed_fingerprint': fingerprint,
                            'published_fingerprint':
                                publication.fingerprint})
                run = self.store.get_run(run.run_id)
                return RunResult(run, area_results,
                                 self._publish_receipt(run.run_id, receipt_id))
            self.store.set_run_status(
                run.run_id, RUN_REUSED,
                note='reusing %s' % publication.publication_id)
            kind = RECEIPT_REUSED

        receipt_id = self.store.record_publish_receipt(
            run.run_id, kind, publication,
            self.store.get_run(run.run_id).status,
            detail={'parent_edition_id': parent.parent_edition_id})
        run = self.store.get_run(run.run_id)
        return RunResult(run, area_results,
                         self._publish_receipt(run.run_id, receipt_id))

    def _resolve_parent(self, day: str,
                        parent_edition_id: Optional[str]) -> ParentEdition:
        if parent_edition_id is not None:
            parent = self.store.get_parent_edition(parent_edition_id)
            if parent is None:
                raise KeyError('unknown parent edition %r' %
                               parent_edition_id)
            if parent.day != day:
                raise ValueError('parent edition %r belongs to %r, not %r' %
                                 (parent_edition_id, parent.day, day))
            return parent

        # Default to the newest parent edition defined for the day.
        rows = self.store.conn.execute(
            'select parent_edition_id from parent_editions where day = ? '
            'order by created_at desc, parent_edition_id desc limit 1',
            (day,)).fetchone()
        if rows is None:
            raise KeyError('no parent edition defined for %r' % day)
        return self.store.get_parent_edition(rows['parent_edition_id'])

    def _build_payload(self, parent: ParentEdition, day: str,
                       slots: Dict[str, Dict[str, Any]],
                       fingerprint: str) -> Dict[str, Any]:
        lines = []
        for area in sorted(slots):
            for record in slots[area]['records']:
                line = dict(record)
                line['area'] = area
                lines.append(line)
        return {
            'parent_edition_id': parent.parent_edition_id,
            'day': day,
            'label': parent.label,
            'fingerprint': fingerprint,
            'slots': {area: {
                'edition_id': info['edition_id'],
                'input_fingerprint': info['input_fingerprint'],
                'subjob_id': info['subjob_id'],
                'sha256': info['sha256'],
                'record_count': info['record_count'],
            } for area, info in sorted(slots.items())},
            'lines': lines,
            'totals': {area: slots[area]['record_count']
                       for area in sorted(slots)},
        }

    def _publish_receipt(self, run_id: str,
                         receipt_id: str) -> Dict[str, Any]:
        for receipt in self.store.publish_receipts_for(run_id):
            if receipt['receipt_id'] == receipt_id:
                return receipt
        raise KeyError('missing receipt %r' % receipt_id)

    # -- read / audit APIs ---------------------------------------------------

    def current_receipt(self, day: str,
                        parent_edition_id: Optional[str] = None
                        ) -> Optional[Dict[str, Any]]:
        """The receipt for the current published parent table, if any."""
        publication = self.store.current_publication(day, parent_edition_id)
        if publication is None:
            return None
        return {
            'kind': RECEIPT_REUSED,
            'publication': publication.to_dict(),
            'run_status': RUN_REUSED,
            'published': False,
            'already_published': True,
            'receipt_id': None,
            'missing_areas': [],
            'detail': {'read_only_view': True},
        }

    def rerun_receipt(self, day: str,
                      parent_edition_id: Optional[str] = None
                      ) -> Optional[Dict[str, Any]]:
        """Explain which trigger published and which reused, after a restart.

        Reads only durable state, so it is safe to call from a fresh process.
        """
        if parent_edition_id is None:
            publication = self.store.current_publication(day)
        else:
            publication = self.store.publication_for(day, parent_edition_id)
        if publication is None:
            return None
        runs = self.store.runs_for(day, publication.parent_edition_id)
        triggers = []
        for run in runs:
            receipts = self.store.publish_receipts_for(run.run_id)
            latest = receipts[-1] if receipts else None
            subjobs = self.store.subjob_receipts_for(run_id=run.run_id)
            triggers.append({
                'run_id': run.run_id,
                'trigger': run.trigger,
                'status': run.status,
                'publish_kind': latest['kind'] if latest else None,
                'published_by_this_run':
                    bool(latest and latest['kind'] == RECEIPT_PUBLISHED),
                'reused_same_publication':
                    bool(latest and latest['kind'] == RECEIPT_REUSED),
                'publication_id': publication.publication_id,
                'subjobs': [{
                    'area': item['area'],
                    'kind': item['kind'],
                    'reused': item['reused'],
                    'reader_called': item['reader_called'],
                    'subjob_id': (item['subjob'] or {}).get('subjob_id'),
                    'sha256': (item['subjob'] or {}).get('sha256'),
                } for item in subjobs],
            })
        publisher = next((item for item in triggers
                          if item['published_by_this_run']), None)
        return {
            'day': day,
            'publication': publication.to_dict(),
            'parent_edition_id': publication.parent_edition_id,
            'published_by_run': publication.published_by_run,
            'published_by_trigger': publication.published_by_trigger,
            'triggers': triggers,
            'publisher': publisher,
        }

    def old_reports(self, day: str) -> List[Dict[str, Any]]:
        """All parent publications for the day, oldest first (read-only)."""
        rows = self.store.conn.execute(
            'select * from publications where day = ? '
            'order by published_at, publication_id', (day,)).fetchall()
        return [self.store._publication_row(row).to_dict() for row in rows]

    def publication_for(self, day: str,
                        parent_edition_id: str) -> Optional[Dict[str, Any]]:
        publication = self.store.publication_for(day, parent_edition_id)
        return None if publication is None else publication.to_dict()
