"""Helper for building scenario CloudEvents with deterministic identities."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from cloudevents.core.v1.event import CloudEvent
from siteintake.clock import parse_instant

DEFAULT_EVENT_TYPE = "gsb1109.site.meter.reading"


def build_reading_event(
    *,
    ce_id: str,
    source: str,
    data: dict[str, Any],
    issued_at: str | datetime | None = None,
    event_type: str = DEFAULT_EVENT_TYPE,
    datacontenttype: str = "application/json",
) -> CloudEvent:
    """Build a v1.0 CloudEvent carrying a site meter reading in ``data``.

    The CloudEvents ``source`` is the SDK-visible declared display site;
    authoritative attribution always comes from signed receipts and the
    separate transport marker.
    """

    attributes: dict[str, Any] = {
        "specversion": "1.0",
        "type": event_type,
        "source": source,
        "id": ce_id,
        "datacontenttype": datacontenttype,
    }
    moment = parse_instant(issued_at) if issued_at is not None else None
    if moment is not None:
        attributes["time"] = moment.astimezone()
    return CloudEvent(attributes=attributes, data=data)


def reading_data(
    *,
    fact_id: str,
    business_source: str,
    site: str,
    qty: float,
    issued_at: str,
    metric: str = "grid_energy_kwh",
    equivalence_receipt: str | None = None,
    correction_receipt: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "fact_id": fact_id,
        "business_source": business_source,
        "site": site,
        "metric": metric,
        "qty": qty,
        "issued_at": issued_at,
    }
    if equivalence_receipt:
        data["equivalence_receipt"] = equivalence_receipt
    if correction_receipt:
        data["correction_receipt"] = correction_receipt
    if extra:
        data.update(extra)
    return data
