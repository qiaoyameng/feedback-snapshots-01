"""Migration engine: raw rows -> audited fact rows."""

import csv
import os
from dataclasses import asdict

from .models import FactTransaction, PageSubtotal, QuarantinedRow
from .signing import SigningLedger


def natural_key(txn):
    """Identity used to collapse repeated sends / correction re-sends."""
    return txn.group_code, txn.trade_no


class MigrationResult:
    def __init__(self):
        self.facts = []
        self.quarantine = []
        self.subtotals = []
        self.duplicates = []
        self.reopens = []

    def write(self, output_dir):
        os.makedirs(output_dir, exist_ok=True)
        self._write_facts(os.path.join(output_dir, "fact_transactions.csv"))
        self._write_quarantine(os.path.join(output_dir, "quarantine.csv"))
        self._write_subtotals(os.path.join(output_dir, "section_boundaries.csv"))
        self._write_duplicates(os.path.join(output_dir, "duplicate_sends.csv"))
        self._write_reopens(os.path.join(output_dir, "reopen_manifest.csv"))

    def _write_facts(self, path):
        fields = [
            "txn_id", "trade_no", "group_code", "group_name",
            "effective_unit", "resolution_basis", "quantity", "amount",
            "source_doc", "source_sheet", "source_rowx",
            "covered_original_range", "confirmation_version",
        ]
        with open(path, "w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            for fact in self.facts:
                writer.writerow({key: getattr(fact, key) for key in fields})

    def _write_quarantine(self, path):
        fields = [
            "txn_id", "reason", "source_doc", "source_sheet",
            "source_rowx", "raw_payload",
        ]
        with open(path, "w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            for row in self.quarantine:
                writer.writerow(asdict(row))

    def _write_subtotals(self, path):
        fields = [
            "doc_id", "sheet_name", "page_label", "group_code", "group_name",
            "subtotal_rowx", "section_row_lo", "section_row_hi",
            "boundary_with", "layout_version",
        ]
        with open(path, "w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            for row in self.subtotals:
                writer.writerow(asdict(row))

    def _write_duplicates(self, path):
        fields = [
            "natural_key", "kept_txn_id", "ignored_txn_id", "note",
        ]
        with open(path, "w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            for row in self.duplicates:
                writer.writerow(row)

    def _write_reopens(self, path):
        fields = [
            "doc_id", "sheet_name", "page_label", "layout_version",
            "section_count", "fact_count", "quarantine_count",
        ]
        with open(path, "w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            for row in self.reopens:
                writer.writerow(row)


def migrate(parsed_sheets, signing_events, output_dir):
    ledger = SigningLedger(signing_events)
    result = MigrationResult()

    winners = {}
    for parsed in parsed_sheets:
        result.reopens.append({
            "doc_id": parsed.doc_id,
            "sheet_name": parsed.sheet_name,
            "page_label": parsed.page_label,
            "layout_version": parsed.layout_version.value,
            "section_count": len(parsed.sections),
            "fact_count": 0,
            "quarantine_count": len(parsed.quarantine),
        })
        for raw in parsed.quarantine:
            result.quarantine.append(QuarantinedRow(**raw))

        for txn in parsed.transactions:
            key = natural_key(txn)
            if key in winners:
                previous = winners[key]
                result.duplicates.append({
                    "natural_key": "|".join(key),
                    "kept_txn_id": txn.source.txn_id,
                    "ignored_txn_id": previous.source.txn_id,
                    "note": "repeated send/correction applied in place, no new row",
                })
            # Latest delivery wins (corrections update the existing fact).
            winners[key] = txn

    for key, txn in sorted(
        winners.items(),
        key=lambda item: (
            item[1].source.doc_id,
            item[1].source.sheet_name,
            item[1].source.rowx,
        ),
    ):
        resolution = ledger.resolve(txn)
        fact = FactTransaction(
            txn_id=txn.source.txn_id,
            trade_no=txn.trade_no,
            group_code=txn.group_code,
            group_name=txn.group_name,
            effective_unit=resolution.unit,
            quantity=txn.quantity,
            amount=txn.amount,
            source_doc=txn.source.doc_id,
            source_sheet=txn.source.sheet_name,
            source_rowx=txn.source.rowx,
            covered_original_range=txn.covered_original_range.as_text(),
            confirmation_version=txn.confirmation_version.value,
            resolution_basis=resolution.basis.value,
        )
        result.facts.append(fact)

    for parsed in parsed_sheets:
        for section in parsed.sections:
            result.subtotals.append(PageSubtotal(
                doc_id=section.doc_id,
                sheet_name=section.sheet_name,
                page_label=section.page_label,
                group_code=section.group_code,
                group_name=section.group_name,
                subtotal_rowx=section.subtotal_rowx,
                section_row_lo=section.row_lo,
                section_row_hi=section.row_hi,
                boundary_with=section.boundary_note,
                layout_version=section.layout_version.value,
            ))

    counts = {}
    for reopen in result.reopens:
        key = (reopen["doc_id"], reopen["sheet_name"])
        counts[key] = 0
    for fact in result.facts:
        key = (fact.source_doc, fact.source_sheet)
        counts[key] = counts.get(key, 0) + 1
    for reopen in result.reopens:
        reopen["fact_count"] = counts[(reopen["doc_id"], reopen["sheet_name"])]

    result.write(output_dir)
    return result
