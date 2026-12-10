"""Event-sourced reconciliation ledger.

Design rules encoded here:

* A supplement updates the same record; it never creates a second record for
  the same (region, model, record id).
* Facts are aggregated, not blindly summed in arrival order. Base-first and
  supplement-first deliveries therefore resolve to the same confirmed total.
* An unresolved conflict preserves the first confirmed base (or the baseline
  report) and blocks only that record. Other records still publish.
* A blank quantity stays None. It is not proof of zero, and it is not
  overwritten by an unrelated later page.
* Merged-cell inheritance is resolved at parse time and reported cell by cell.
  Spans never cross a table-group boundary.
* A withdrawal is effective only when a dedicated marker names the version it
  reverses and that version matches the publication signature. A bare reuse of
  the same record id is not a withdrawal.
* Cutoffs replay the same facts under a timestamp filter, so each cutoff's
  confirmed quantity, blank origin and formal withdrawal can be recovered.
* Duplicate deliveries of the same page contribute no new records.
"""

from dataclasses import dataclass, field as dc_field

from .normalize import clean_text, parse_iso


CONFIRMED = "confirmed"
BLANK = "blank"
CONFLICT = "conflict"
WITHDRAWN = "withdrawn"

FIELD_NAMES = ("region", "model", "record", "qty", "status")


def _order_key(row):
    stamp = parse_iso(row.get("received_at"))
    return (
        stamp.timestamp() if stamp else float("-inf"),
        row.get("page_no") or 0,
        row.get("table_index") or 0,
        row.get("group_index") or 0,
        row.get("row_index") or 0,
    )


def _quote(row, field_name):
    field = (row.get("fields") or {}).get(field_name)
    if not field:
        return {}
    return {
        "cell_id": field.get("cell_id"),
        "kind": field.get("kind"),
        "value": field.get("value"),
        "raw": field.get("raw"),
        "anchor": field.get("anchor"),
        "span": field.get("span"),
    }


def origin_of(row):
    return {
        "document_id": row["document_id"],
        "source_path": row.get("source_path"),
        "received_at": row.get("received_at"),
        "publication_version": row.get("publication_version"),
        "page_no": row.get("page_no"),
        "table_index": row.get("table_index"),
        "group_index": row.get("group_index"),
        "group_id": "%s:p%s:t%s:g%s" % (
            row["document_id"], row.get("page_no"),
            row.get("table_index"), row.get("group_index"),
        ),
        "row_index": row.get("row_index"),
        "source_row": row.get("source_row"),
        "cells": {name: _quote(row, name) for name in FIELD_NAMES},
    }


def _qty_kind(row):
    field = (row.get("fields") or {}).get("qty") or {}
    return field.get("kind")


def _value_signature(row):
    return (
        clean_text(row.get("region")),
        clean_text(row.get("model")),
        clean_text(row.get("record_id")),
        row.get("qty"),
        clean_text(row.get("status")),
        bool(row.get("withdrawal")),
        clean_text((row.get("withdrawal") or {}).get("target_version")),
    )


@dataclass
class Observation:
    row: dict
    role: str
    accepted_qty: object
    note: str = ""
    reason: str = ""

    def to_dict(self):
        return {
            "role": self.role,
            "accepted_qty": self.accepted_qty,
            "note": self.note,
            "reason": self.reason,
            "origin": origin_of(self.row),
        }


@dataclass
class Record:
    region: str
    model: str
    record_id: str
    observations: list = dc_field(default_factory=list)
    base_quantity: object = None
    base_origin: object = None
    base_kind: str = ""
    bases: list = dc_field(default_factory=list)
    blanks: list = dc_field(default_factory=list)
    group_writes: list = dc_field(default_factory=list)
    supplements: list = dc_field(default_factory=list)
    conflicts: list = dc_field(default_factory=list)
    deferred: list = dc_field(default_factory=list)
    baseline: object = None
    withdrawn: bool = False
    withdrawal_origin: object = None

    @property
    def key(self):
        return (self.region, self.model, self.record_id)

    def confirmed_quantity(self):
        if self.withdrawn:
            return 0
        if self.baseline is not None:
            return self.baseline["confirmed_quantity"]
        if self.supplements and not self.conflicts:
            total = self.base_quantity
            if total is None:
                total = 0
            return total + sum(item["qty"] for item in self.supplements)
        if self.base_quantity is not None:
            return self.base_quantity
        return None

    def state(self):
        if self.withdrawn:
            return WITHDRAWN
        if self.baseline is not None and self.baseline.get("state") == WITHDRAWN:
            return WITHDRAWN
        if self.conflicts or self.deferred:
            return CONFLICT
        if self.confirmed_quantity() is None:
            return BLANK
        return CONFIRMED

    def supplement_total(self):
        return sum(item["qty"] for item in self.supplements)

    def blank_origin(self):
        if self.base_kind == "explicit_blank" and self.base_origin is not None:
            return self.base_origin
        return None

    def to_dict(self):
        return {
            "key": {
                "region": self.region,
                "model": self.model,
                "record_id": self.record_id,
            },
            "state": self.state(),
            "confirmed_quantity": self.confirmed_quantity(),
            "base": {
                "quantity": self.base_quantity,
                "kind": self.base_kind,
                "origin": self.base_origin,
            },
            "base_quantity": self.base_quantity,
            "supplements": [dict(item) for item in self.supplements],
            "supplement_total": sum(item["qty"] for item in self.supplements),
            "baseline": self.baseline,
            "blank_origin": self.blank_origin(),
            "withdrawal": {
                "effective": self.withdrawn,
                "origin": self.withdrawal_origin,
            },
            "withdrawn": self.withdrawn,
            "conflicts": [dict(item) for item in self.conflicts],
            "deferred": [dict(item) for item in self.deferred],
            "observations": [item.to_dict() for item in self.observations],
            "base_observations": [dict(item) for item in self.bases],
            "blank_observations": [dict(item) for item in self.blanks],
            "group_writes": [dict(item) for item in self.group_writes],
        }


def _withdrawal_effect(row):
    marker = row.get("withdrawal") or {}
    version = clean_text(row.get("publication_version"))
    declared = row.get("version_declared")
    target = clean_text(marker.get("target_version"))
    if not marker.get("has_dedicated_marker"):
        return False, "withdrawal has no dedicated marker"
    if not declared or not version or version.casefold() == "unsigned":
        return False, "publication has no version signature"
    if not target:
        return False, "withdrawal marker does not name a version"
    if target.casefold() != version.casefold():
        return False, "withdrawal names %s but publication signature is %s" % (target, version)
    return True, "withdrawal names the publication signature"


def _deferred(row, reason, qty=None):
    return {"reason": reason, "quantity": qty, "origin": origin_of(row)}





def _supplement_row(row):
    kind = (row.get("page_kind") or "").casefold()
    return kind in ("supplement", "补页", "补件", "追加", "附加")


class Ledger:
    def __init__(self, rows, baseline_records=None):
        self.rows = list(rows or [])
        self.baseline_records = dict(baseline_records or {})
        self.records = {}
        self.duplicates = []
        self.ignored = []
        self.warnings = []
        self.page_duplicates = []
        self._seen_rows = set()
        self.prior_writes = []
        self.history_events = []

    def build(self):
        for key in sorted(self.baseline_records):
            self._new_record(key)
        ordered = sorted(self.rows, key=_order_key)
        self._dedupe_pages(ordered)
        ordered = [row for row in ordered if not row.get("_dropped")]
        for row in ordered:
            self._ingest(row)
        self._resolve()
        return self

    def _dedupe_pages(self, ordered):
        pages = {}
        for row in ordered:
            if row.get("is_header") or row.get("is_repeat_preview"):
                continue
            if not clean_text(row.get("record_id")):
                continue
            page_key = (
                clean_text(row.get("signature_digest") or row.get("document_id")),
                row.get("page_no") or 0,
                row.get("table_index") or 0,
                row.get("group_index") or 0,
            )
            pages.setdefault(page_key, []).append(row)
        seen = {}
        for page_key, rows in pages.items():
            content = tuple(sorted(_value_signature(row) for row in rows))
            if content in seen:
                for row in rows:
                    row["_dropped"] = True
                self.page_duplicates.append({
                    "document_id": rows[0].get("document_id"),
                    "page_no": rows[0].get("page_no"),
                    "reason": "page content already delivered",
                    "first_seen": seen[content],
                })
            else:
                seen[content] = rows[0].get("document_id")

    def _record_key(self, row):
        return (
            clean_text(row.get("region")),
            clean_text(row.get("model")),
            clean_text(row.get("record_id")),
        )

    def _get_record(self, key):
        if key not in self.records:
            return self._new_record(key)
        return self.records[key]

    def _new_record(self, key):
        record = Record(*key)
        baseline = self.baseline_records.get(key)
        if baseline:
            record.baseline = {
                "confirmed_quantity": baseline.get("confirmed_quantity"),
                "origin": baseline.get("origin") or {"kind": "prior_report", "label": baseline.get("label")},
                "label": baseline.get("label"),
                "state": baseline.get("state") or CONFIRMED,
            }
            record.base_quantity = baseline.get("confirmed_quantity")
            record.base_origin = record.baseline["origin"]
            record.base_kind = "baseline"
        self.records[key] = record
        return record

    def _ingest(self, row):
        if row.get("is_repeat_preview"):
            self.ignored.append({
                "document_id": row.get("document_id"),
                "page_no": row.get("page_no"),
                "row_index": row.get("row_index"),
                "record_id": row.get("record_id"),
                "reason": "marked repeat preview of the next page",
            })
            return
        if not clean_text(row.get("record_id")):
            self.ignored.append({
                "document_id": row.get("document_id"),
                "page_no": row.get("page_no"),
                "row_index": row.get("row_index"),
                "reason": "row has no record identity",
            })
            return
        row_fp = (
            _value_signature(row),
            clean_text(row.get("publication_version")),
            row.get("page_no"),
        )
        if row_fp in self._seen_rows:
            self.duplicates.append({
                "document_id": row.get("document_id"),
                "page_no": row.get("page_no"),
                "row_index": row.get("row_index"),
                "record_id": row.get("record_id"),
                "reason": "identical row already observed",
            })
            return
        self._seen_rows.add(row_fp)
        record = self._get_record(self._record_key(row))
        qty = row.get("qty")
        kind = _qty_kind(row)
        if row.get("withdrawal"):
            self._ingest_withdrawal(record, row, qty)
            return
        if qty is None:
            record.observations.append(Observation(row, "blank", None, "empty or unresolved quantity cell"))
            record.blanks.append({"origin": origin_of(row), "kind": kind})
            return
        if _supplement_row(row):
            for item in record.supplements:
                if _same_group(item["origin"], row) and item["qty"] == qty:
                    record.group_writes.append({
                        "kind": "repeated_supplement",
                        "quantity": qty,
                        "origin": origin_of(row),
                        "first_origin": item["origin"],
                    })
                    record.observations.append(Observation(row, "supplement_repeat", qty, "same group and value"))
                    return
            record.supplements.append({"qty": qty, "origin": origin_of(row), "role": "supplement"})
            record.observations.append(Observation(row, "supplement", qty))
            if not record.bases:
                self.history_events.append({
                    "event": "supplement_before_base",
                    "record_id": row.get("record_id"),
                    "region": row.get("region"),
                    "model": row.get("model"),
                    "quantity": qty,
                    "received_at": row.get("received_at"),
                    "origin": origin_of(row),
                })
            return
        record.bases.append({"qty": qty, "origin": origin_of(row), "kind": kind})
        record.observations.append(Observation(row, "base", qty))

    def _ingest_withdrawal(self, record, row, qty):
        effective, reason = _withdrawal_effect(row)
        record.observations.append(Observation(
            row, "withdrawal", 0 if effective else None, reason, reason
        ))
        if effective:
            record.withdrawn = True
            record.withdrawal_origin = origin_of(row)
        else:
            record.deferred.append(_deferred(row, reason, qty))

    def _resolve(self):
        for key in sorted(self.records):
            record = self.records[key]
            if record.baseline is not None:
                record.base_quantity = record.baseline["confirmed_quantity"]
                record.base_origin = record.baseline["origin"]
                record.base_kind = "baseline"
                if record.baseline.get("state") == WITHDRAWN:
                    record.withdrawn = True
                    record.withdrawal_origin = record.baseline["origin"]
            if record.withdrawn:
                record.base_quantity = None
                record.supplements = []
                continue
            if record.baseline is not None or record.bases:
                self._resolve_with_base(record)
            elif record.blanks and record.supplements:
                if len({item["qty"] for item in record.supplements}) > 1:
                    record.conflicts.append({
                        "reason": "multiple distinct supplement quantities",
                        "quantities": sorted({item["qty"] for item in record.supplements}),
                        "retained_base": None,
                        "origins": [item["origin"] for item in record.supplements],
                    })
                    record.supplements = []
                record.base_quantity = None
                record.base_kind = "explicit_blank"
                record.base_origin = record.blanks[0]["origin"]
            elif record.supplements:
                if len({item["qty"] for item in record.supplements}) > 1:
                    record.conflicts.append({
                        "reason": "multiple distinct supplement quantities arrive before a base",
                        "quantities": sorted({item["qty"] for item in record.supplements}),
                        "retained_base": None,
                        "origins": [item["origin"] for item in record.supplements],
                    })
                    record.supplements = []
                else:
                    quantity = sum(item["qty"] for item in record.supplements)
                    record.base_quantity = quantity
                    record.base_kind = "supplement_first"
                    record.base_origin = record.supplements[0]["origin"]
                    record.supplements = []
                if record.blanks:
                    record.base_kind = "explicit_blank"
                    record.base_origin = record.blanks[0]["origin"]
            else:
                record.base_quantity = None
                if record.blanks:
                    record.base_kind = "explicit_blank"
                    record.base_origin = record.blanks[0]["origin"]

    def _earliest(self, items):
        return min(items, key=lambda item: _order_key({
            "received_at": item["origin"].get("received_at"),
            "page_no": item["origin"].get("page_no"),
            "table_index": item["origin"].get("table_index"),
            "group_index": item["origin"].get("group_index"),
            "row_index": item["origin"].get("row_index"),
        }))

    def _priority_base(self, record):
        first = self._earliest(record.bases)
        chosen = first
        for item in record.bases:
            if item["kind"] == "explicit" and self._qty_kind_from_origin(item) not in ("inherited",):
                chosen = item
                break
        return chosen

    def _qty_kind_from_origin(self, item):
        cells = item["origin"].get("cells") or {}
        return (cells.get("qty") or {}).get("kind")

    def _suggested_base(self, record):
        """Pair a lone pre-base supplement with its matching base group.

        When a supplement page arrives before page 1, rows such as R-500 are
        typed as supplements but the supplement group only fills the still-blank
        row. A page-1 row for the same (region, model, record) is the base; an
        explicit 4 or 6 on that group remains a conflict.
        """
        if not record.bases or not record.supplements:
            return None
        matched = [
            item for item in record.supplements
            if parse_iso(item["origin"].get("received_at")) < parse_iso(record.base_origin.get("received_at"))
            and any(
                _same_record_between(item["origin"], base["origin"])
                for base in record.bases
            )
        ]
        if not matched:
            return None
        return matched[0]

    def _resolve_with_base(self, record):
        baseline_qty = None
        retained = None
        if record.baseline is not None:
            baseline_qty = record.baseline["confirmed_quantity"]
            retained = record.baseline["origin"]
        elif record.bases:
            chosen = self._priority_base(record)
            baseline_qty = chosen["qty"]
            retained = chosen["origin"]
            record.base_origin = chosen["origin"]
            record.base_kind = chosen["kind"]
        suggested = self._suggested_base(record) if record.baseline is None else None
        if suggested is not None and suggested["qty"] != baseline_qty:
            record.conflicts.append({
                "reason": "pre-base supplement disagrees with the base page",
                "retained": baseline_qty,
                "current": suggested["qty"],
                "origin": suggested["origin"],
                "retained_origin": retained,
            })
            record.supplements = [
                item for item in record.supplements if item is not suggested
            ]
        distinct_bases = {item["qty"] for item in record.bases}
        if record.baseline is not None:
            for item in record.bases:
                if item["qty"] != baseline_qty:
                    record.conflicts.append({
                        "reason": "base differs from the prior report",
                        "prior_report": baseline_qty,
                        "current": item["qty"],
                        "origin": item["origin"],
                        "prior_origin": record.baseline["origin"],
                    })
        elif len(distinct_bases) > 1:
            for item in record.bases:
                if item["qty"] != baseline_qty:
                    record.conflicts.append({
                        "reason": "two base observations disagree",
                        "retained": baseline_qty,
                        "current": item["qty"],
                        "origin": item["origin"],
                        "retained_origin": retained,
                        "base_origin": record.base_origin,
                    })
        if record.bases:
            kept = [item for item in record.bases if item["qty"] == baseline_qty]
            for item in record.bases:
                if item["qty"] != record.base_quantity:
                    self.prior_writes.append({
                        "kind": "rejected_base",
                        "record_id": record.record_id,
                        "quantity": item["qty"],
                        "origin": item["origin"],
                        "retained": record.base_quantity,
                        "retained_origin": record.base_origin,
                    })
            if record.baseline is None:
                chosen = next(
                    (item for item in kept if self._qty_kind_from_origin(item) not in ("inherited",)),
                    kept[0] if kept else record.bases[0],
                )
                record.base_origin = chosen["origin"]
                record.base_kind = chosen["kind"]
            record.base_quantity = baseline_qty
            for extra in record.bases:
                if extra["qty"] == baseline_qty and record.base_origin is not None and extra["origin"] != record.base_origin:
                    self.prior_writes.append({
                        "kind": "duplicate_base",
                        "record_id": record.record_id,
                        "quantity": extra["qty"],
                        "origin": extra["origin"],
                        "base_origin": record.base_origin,
                    })
        dropped = {
            id(item) for item in record.supplements
            if any(_same_group(item["origin"], gw["origin"]) and item["qty"] == gw["quantity"] for gw in record.group_writes)
        }
        record.supplements = [item for item in record.supplements if id(item) not in dropped]
        distinct = sorted({item["qty"] for item in record.supplements})
        if len(distinct) > 1:
            record.conflicts.append({
                "reason": "multiple distinct supplement quantities",
                "quantities": distinct,
                "retained_base": baseline_qty,
                "origins": [item["origin"] for item in record.supplements],
            })
            record.supplements = []
            return
        if not distinct:
            return
        supplement_qty = distinct[0]
        if record.baseline is not None and supplement_qty != baseline_qty:
            record.conflicts.append({
                "reason": "supplement differs from the prior report",
                "prior_report": baseline_qty,
                "current": supplement_qty,
                "origin": record.supplements[0]["origin"],
                "prior_origin": record.baseline["origin"],
            })
            record.supplements = []
            return
        if baseline_qty is not None and supplement_qty == baseline_qty:
            record.supplements = []
            self.warnings.append(
                "%s/%s/%s: one supplement equals the base; treated as a duplicate"
                % (record.region, record.model, record.record_id)
            )


def _same_group(first, row):
    return (
        first.get("document_id") == row.get("document_id")
        and first.get("page_no") == row.get("page_no")
        and first.get("table_index") == row.get("table_index")
        and first.get("group_index") == row.get("group_index")
    )


def _same_record_between(first, second):
    for key in ("region", "model", "record"):
        a = ((first.get("cells") or {}).get(key) or {}).get("value")
        b = ((second.get("cells") or {}).get(key) or {}).get("value")
        if clean_text(a) != clean_text(b):
            return False
    return True


def reopen_manifest(manifest):
    """Return a compact, deterministic view suitable for reopening."""
    regions = manifest.get("regions", {})
    return {
        "totals": manifest.get("totals", {}),
        "regions": {
            region: {
                "confirmed_total": data.get("confirmed_total"),
                "record_count": data.get("record_count"),
                "unresolved_count": data.get("unresolved_count"),
                "records": [
                    {
                        "record_id": item.get("record_id"),
                        "model": item.get("model"),
                        "state": item.get("state"),
                        "confirmed_quantity": item.get("confirmed_quantity"),
                        "origin": item.get("origin"),
                        "blank_origin": item.get("blank_origin"),
                        "withdrawal": item.get("withdrawal"),
                    }
                    for item in data.get("records", [])
                ],
            }
            for region, data in sorted(regions.items())
        },
        "unresolved": manifest.get("unresolved", []),
    }


def compare_cutoffs(left, right):
    """Compare two cutoff snapshots by record-level confirmed quantity."""
    changes = {}
    for key, before in left.get("records", {}).items():
        current = right.get("records", {}).get(key)
        if current is None:
            changes[key] = {"removed": before.get("confirmed_quantity")}
        elif before.get("confirmed_quantity") != current.get("confirmed_quantity"):
            changes[key] = {
                "from": before.get("confirmed_quantity"),
                "to": current.get("confirmed_quantity"),
            }
        elif before.get("state") != current.get("state"):
            changes[key] = {"state_from": before.get("state"), "state_to": current.get("state")}
    for key, current in right.get("records", {}).items():
        if key not in left.get("records", {}):
            changes[key] = {"added": current.get("confirmed_quantity")}
    return changes


def unresolved(ledger):
    result = []
    for key in sorted(ledger.records):
        record = ledger.records[key]
        if record.conflicts or record.deferred:
            sources = []
            for item in record.supplements:
                sources.append({"kind": "accepted_supplement", "origin": item["origin"]})
            for item in record.bases:
                sources.append({"kind": "base", "origin": item["origin"]})
            for item in record.conflicts:
                if item.get("origins"):
                    for origin in item["origins"]:
                        sources.append({"kind": "conflicting_supplement", "origin": origin})
                elif item.get("origin"):
                    sources.append({"kind": "conflicting_observation", "origin": item["origin"]})
            for item in record.deferred:
                sources.append({"kind": "deferred", "origin": item["origin"]})
            result.append({
                "region": record.region,
                "model": record.model,
                "record_id": record.record_id,
                "state": record.state(),
                "confirmed_quantity": record.confirmed_quantity(),
                "conflicts": [dict(item) for item in record.conflicts],
                "deferred": [dict(item) for item in record.deferred],
                "sources": sources,
            })
    return result


def confirmed_totals(ledger):
    totals = {}
    for key in sorted(ledger.records):
        record = ledger.records[key]
        quantity = record.confirmed_quantity()
        if quantity is None:
            continue
        totals[record.region] = totals.get(record.region, 0) + quantity
    return totals


def region_manifest(ledger):
    regions = {}
    for key in sorted(ledger.records):
        record = ledger.records[key]
        entry = {
            "model": record.model,
            "record_id": record.record_id,
            "state": record.state(),
            "confirmed_quantity": record.confirmed_quantity(),
            "origin": record.base_origin,
            "base_kind": record.base_kind,
            "blank_origin": record.blank_origin(),
            "supplement_origins": [item["origin"] for item in record.supplements],
            "withdrawal": {
                "effective": record.withdrawn,
                "origin": record.withdrawal_origin,
            },
            "unresolved": bool(record.conflicts or record.deferred),
        }
        regions.setdefault(record.region, {
            "region": record.region,
            "confirmed_total": 0,
            "record_count": 0,
            "blank_count": 0,
            "withdrawal_count": 0,
            "unresolved_count": 0,
            "records": [],
        })
        summary = regions[record.region]
        summary["records"].append(entry)
        summary["record_count"] += 1
        if entry["confirmed_quantity"] is not None:
            summary["confirmed_total"] += entry["confirmed_quantity"]
        if entry["state"] == BLANK:
            summary["blank_count"] += 1
        if entry["state"] == WITHDRAWN:
            summary["withdrawal_count"] += 1
        if entry["unresolved"]:
            summary["unresolved_count"] += 1
    return {
        "schema": "gsb-region-manifest/v1",
        "regions": regions,
        "totals": {
            region: data["confirmed_total"] for region, data in regions.items()
        },
        "unresolved": unresolved(ledger),
    }


def cutoff_monotonicity(cutoff_snapshots):
    """Report any record whose confirmed total decreases across cutoffs."""
    issues = []
    previous = {}
    for snapshot in cutoff_snapshots:
        current = {
            key: item.get("confirmed_quantity")
            for key, item in snapshot.get("records", {}).items()
        }
        for key, value in current.items():
            before = previous.get(key)
            if before is None:
                continue
            if value is not None and before is not None and value < before:
                issues.append({
                    "record": key,
                    "cutoff": snapshot.get("cutoff"),
                    "from": before,
                    "to": value,
                })
        previous = current
    return issues


def cutoffs(rows, labels, baseline_records=None):
    ordered = sorted(rows, key=_order_key)
    baseline = dict(baseline_records or {})
    result = []
    previous = None
    for label in labels:
        stamp = parse_iso(label)
        if stamp is None:
            raise ValueError("cutoff is not an ISO timestamp: %r" % (label,))
        eligible = [
            row for row in ordered
            if (parse_iso(row.get("received_at")) or stamp) <= stamp
        ]
        excluded = [
            row for row in ordered
            if (parse_iso(row.get("received_at")) or stamp) > stamp
        ]
        ledger = Ledger(eligible, baseline).build()
        manifest = region_manifest(ledger)
        snapshot = {
            "cutoff": label,
            "records": {
                "%s/%s/%s" % key: item.to_dict()
                for key, item in sorted(ledger.records.items())
            },
            "regions": manifest["regions"],
            "totals": manifest["totals"],
            "unresolved": manifest["unresolved"],
            "prior_writes": list(ledger.prior_writes),
            "history_events": list(ledger.history_events),
            "formal_withdrawals": [
                {
                    "region": record.region,
                    "model": record.model,
                    "record_id": record.record_id,
                    "origin": record.withdrawal_origin,
                }
                for record in ledger.records.values() if record.withdrawn
            ],
            "blank_records": [
                {
                    "region": record.region,
                    "model": record.model,
                    "record_id": record.record_id,
                    "origin": record.blank_origin(),
                }
                for record in ledger.records.values() if record.state() == BLANK
            ],
            "included": sorted({
                "%s:p%s:g%s" % (row.get("document_id"), row.get("page_no"), row.get("group_index"))
                for row in eligible
            }),
            "excluded": sorted({
                "%s:p%s:g%s" % (row.get("document_id"), row.get("page_no"), row.get("group_index"))
                for row in excluded
            }),
        }
        if previous is not None:
            changed = {}
            for key, current in snapshot["records"].items():
                before = previous["records"].get(key)
                if before is None:
                    changed[key] = {"appeared": current["confirmed_quantity"]}
                elif before["confirmed_quantity"] != current["confirmed_quantity"]:
                    changed[key] = {
                        "from": before["confirmed_quantity"],
                        "to": current["confirmed_quantity"],
                    }
                elif before["state"] != current["state"]:
                    changed[key] = {"state_from": before["state"], "state_to": current["state"]}
            for key, before in previous["records"].items():
                if key not in snapshot["records"]:
                    changed[key] = {"disappeared": before["confirmed_quantity"]}
            snapshot["changes_since_previous"] = changed
        previous = snapshot
        result.append(snapshot)
    return result
