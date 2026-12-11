"""Versioned work-order migration, built on top of a cattrs converter.

Old (version 1) work orders carry a printed string label in ``mark``.
New (version 2) work orders carry an integer measurement in ``mark`` and
keep the original printed label in ``legacy_mark`` when it is known.

Envelopes are versioned per the issuance manifest, but a version 2
envelope may still wrap a version 1 inner package; the inner package is
migrated on opening regardless of the outer declaration.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from attrs import define

from .converters import Converter
from .errors import CattrsError

__all__ = [
    "BatchResult",
    "Envelope",
    "MigrationConverter",
    "PendingItem",
    "RestorationError",
    "WorkOrderV1",
    "WorkOrderV2",
    "migrate_to_v2",
]

#: Printed labels are zero-padded to this width on the old printed items.
LABEL_WIDTH = 3


@define
class WorkOrderV1:
    """Version 1 work order: ``mark`` is the printed label."""

    mark: str


@define
class WorkOrderV2:
    """Version 2 work order: ``mark`` is the measurement.

    ``legacy_mark`` preserves the version 1 printed label when known.
    """

    mark: int
    legacy_mark: str | None = None


@define
class Envelope:
    """Outer wrapper, versioned per the issuance manifest.

    The inner order is always opened as a version 2 work order; a version
    1 inner package wrapped by a new work order is migrated on opening.
    """

    version: int
    order: WorkOrderV2


class RestorationError(CattrsError):
    """Raised when an item cannot be re-issued in an older format.

    ``attribute`` names the original position that could not be restored.
    """

    def __init__(self, attribute: str, message: str | None = None) -> None:
        self.attribute = attribute
        super().__init__(
            message or f"cannot restore original position {attribute!r}"
        )


@define
class PendingItem:
    """A batch item that failed opening and is held for review."""

    index: int
    payload: Any
    error: Exception


@define
class BatchResult:
    """Receipt for a mixed batch.

    Opening errors only hold the related items for review; confirmed
    items remain accessible.
    """

    confirmed: list[Envelope]
    pending: list[PendingItem]


def migrate_to_v2(order: WorkOrderV1) -> WorkOrderV2:
    """Migrate a version 1 work order, preserving the printed label."""
    return WorkOrderV2(mark=int(order.mark), legacy_mark=order.mark)


class MigrationConverter(Converter):
    """A converter able to open old finished products and new work orders.

    The inherited :meth:`structure`/:meth:`unstructure` entries keep
    working without any migration version; :meth:`unstructure_as` adds
    the version-aware re-issue entry and :meth:`open_batch` opens mixed
    batches with per-item error isolation.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.register_structure_hook(WorkOrderV2, self._structure_work_order_v2)
        self.register_structure_hook(Envelope, self._structure_envelope)
        self.register_unstructure_hook(Envelope, self._unstructure_envelope)

    def _structure_work_order_v2(self, payload: Any, _cl: Any) -> WorkOrderV2:
        if isinstance(payload, WorkOrderV2):
            return payload
        if isinstance(payload, WorkOrderV1):
            return migrate_to_v2(payload)
        if isinstance(payload, Mapping):
            mark = payload["mark"]
            if isinstance(mark, str):
                # An old inner package wrapped by a new work order.
                return migrate_to_v2(WorkOrderV1(mark))
            return WorkOrderV2(mark=mark, legacy_mark=payload.get("legacy_mark"))
        raise RestorationError("mark", f"cannot open {payload!r} as a work order")

    def _structure_envelope(self, payload: Any, _cl: Any) -> Envelope:
        if isinstance(payload, Envelope):
            return payload
        if isinstance(payload, Mapping):
            return Envelope(
                version=payload["version"],
                order=self.structure(payload["order"], WorkOrderV2),
            )
        raise RestorationError("version", f"cannot open {payload!r} as an envelope")

    def _unstructure_envelope(self, envelope: Envelope) -> dict[str, Any]:
        # The outer declaration (`version`) and the inner declaration (the
        # shape of `order`) stay distinguishable in the emitted item.
        return {
            "version": envelope.version,
            "order": self.unstructure(envelope.order),
        }

    def unstructure_as(self, order: WorkOrderV1 | WorkOrderV2, version: int) -> dict[str, Any]:
        """Re-issue *order* in the format declared by *version*.

        Re-issuing under the historical contract (version 1) requires the
        preserved printed label; a bare measurement is never re-issued as
        a guessed old printed item.
        """
        if version == 2:
            if isinstance(order, WorkOrderV1):
                order = migrate_to_v2(order)
            return self.unstructure(order)
        if version == 1:
            if isinstance(order, WorkOrderV1):
                return self.unstructure(order)
            if not order.legacy_mark:
                raise RestorationError(
                    "mark",
                    "cannot restore original position 'mark': "
                    "no preserved printed label in 'legacy_mark'",
                )
            return {"mark": order.legacy_mark}
        raise ValueError(f"unsupported work order version: {version!r}")

    def open_batch(self, payloads: Iterable[Mapping[str, Any]]) -> BatchResult:
        """Open a mixed batch, holding only the failing items for review."""
        confirmed: list[Envelope] = []
        pending: list[PendingItem] = []
        for index, payload in enumerate(payloads):
            try:
                confirmed.append(self.structure(payload, Envelope))
            except Exception as exc:  # noqa: BLE001 - isolate the item, keep the rest
                pending.append(PendingItem(index=index, payload=payload, error=exc))
        return BatchResult(confirmed=confirmed, pending=pending)
