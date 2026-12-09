"""Signed instructions and effective-unit resolution.

Signing events are keyed by ``event_id``: duplicate deliveries (including
correction re-sends) are applied exactly once and never create extra rows.

Defaults bind to the crew *code*, never the display name, so a same-named
crew on another page (different code) is completely unaffected.  An explicit
revocation removes the default for trades after it; per-transaction signs and
valid re-signs still win, and a unit physically present on the trade row is
honored as row data rather than as a default.
"""

from dataclasses import dataclass

from .models import EventType, ResolutionBasis, SigningEvent


@dataclass
class UnitResolution:
    unit: str | None
    basis: ResolutionBasis


class SigningLedger:
    def __init__(self, events):
        # Keep first occurrence of each event_id; repeats are re-sends.
        self._events = {}
        for event in events:
            if event.event_id not in self._events:
                self._events[event.event_id] = event
        self._events = list(sorted(self._events.values(), key=lambda e: e.seq))

    @property
    def events(self):
        return list(self._events)

    def resolve(self, txn):
        per_txn = None
        per_txn_basis = None
        active_default = None
        default_revoked = False

        for event in self._events:
            if event.group_code != txn.group_code:
                continue
            if event.doc_id and event.doc_id != txn.source.doc_id:
                continue
            if event.sheet_name and event.sheet_name != txn.source.sheet_name:
                continue
            if not event.covered_range.contains(txn.source.rowx):
                continue

            if event.event_type in (EventType.SIGN_UNIT, EventType.RESIGN_UNIT):
                if event.txn_ref == txn.source.txn_id:
                    per_txn = event.unit
                    per_txn_basis = (
                        ResolutionBasis.VALID_RESIGN
                        if event.event_type == EventType.RESIGN_UNIT
                        else ResolutionBasis.EXPLICIT_SIGN
                    )
            elif event.event_type == EventType.SIGN_DEFAULT:
                active_default = event.unit
                default_revoked = False
            elif event.event_type == EventType.REVOKE_DEFAULT:
                active_default = None
                default_revoked = True

        if per_txn is not None:
            return UnitResolution(per_txn, per_txn_basis)
        if txn.raw_unit:
            return UnitResolution(txn.raw_unit, ResolutionBasis.ROW_UNIT)
        if active_default is not None and not default_revoked:
            return UnitResolution(active_default, ResolutionBasis.SIGNED_DEFAULT)
        return UnitResolution(None, ResolutionBasis.MISSING)
