"""Coverage-proof validation for supplier weekly reports.

A *full* report may only replace the service days it genuinely proves coverage
for.  Proof consists of:

* a signed marker (signer and/or signature/digest token);
* real coverage dates (a day or an expanded date range);
* page-segment boundaries (page markers with row boundaries);
* non-blank first page / actual record rows;
* an optional content digest that must match the parsed record grid.

A supplement that only contains a blank first page fails this gate and can never
reverse or cancel ledger entries.
"""

from __future__ import annotations

import datetime as dt
import re

from .model import (
    BOUNDARY_RE,
    CANONICAL_FIELD_ORDER,
    HEX_DIGEST_RE,
    PLACEHOLDER_SIGNATURES,
    SEGMENT_MARKER_RE,
    SEGMENT_PAGE_COUNT_RE,
    canonical_record_digest,
    cell_text,
    expand_coverage_days,
    norm_key,
)
from .types import CoverageProof, CoverageSegment, ParsedReport, RowFact


def _parse_boundary(text: str) -> tuple[int | None, int | None]:
    start = end = None
    start_match = re.search(r"起始?行?\s*[:：]?\s*(\d+)", text)
    end_match = re.search(r"结束?行?\s*[:：]?\s*(\d+)", text)
    if start_match:
        start = int(start_match.group(1))
    if end_match:
        end = int(end_match.group(1))
    if start is None:
        match = BOUNDARY_RE.search(text)
        if match and match.group("start"):
            start = int(match.group("start"))
            if match.group("end"):
                end = int(match.group("end"))
    range_match = re.search(r"边界\s*[:：]?\s*(\d+)\s*[-–~至到]\s*(\d+)", text)
    if range_match:
        start, end = int(range_match.group(1)), int(range_match.group(2))
    return start, end


def extract_segments(report: ParsedReport) -> list[CoverageSegment]:
    segments: list[CoverageSegment] = []
    index = 0
    for row in report.rows:
        marker = SEGMENT_MARKER_RE.search(row.text)
        if not marker:
            continue
        start_row, end_row = _parse_boundary(row.text)
        declared_days = expand_coverage_days(row.text)
        page_no = (
            marker.group("cn_page") or marker.group("seg_page")
            or marker.group("en_page") or marker.group("p_page") or str(index + 1)
        )
        page_count_match = SEGMENT_PAGE_COUNT_RE.search(row.text)
        page_count = int(page_count_match.group("pages")) if page_count_match else None
        segments.append(
            CoverageSegment(
                index=index,
                sheet=row.sheet,
                marker_row=row.row_number,
                page_no=int(page_no),
                page_count=page_count,
                declared_days=declared_days,
                start_row=start_row,
                end_row=end_row,
                raw_text=row.text,
            )
        )
        index += 1

    if not segments:
        # Fallback: a workbook may encode page segments as separate worksheets
        # (sheet names like ``第1页`` / ``P1``).  The worksheet extent is the
        # page-segment boundary in that representation.
        sheet_rows: dict[str, int] = {}
        sheet_order: list[str] = []
        for row in report.rows:
            if row.sheet not in sheet_rows:
                sheet_rows[row.sheet] = 0
                sheet_order.append(row.sheet)
            sheet_rows[row.sheet] += 1
        for sheet_index, sheet_name in enumerate(sheet_order, start=1):
            page_match = re.search(r"(\d+)", sheet_name)
            page_no = int(page_match.group(1)) if page_match else sheet_index
            segments.append(
                CoverageSegment(
                    index=len(segments),
                    sheet=sheet_name,
                    marker_row=None,
                    page_no=page_no,
                    page_count=len(sheet_order),
                    declared_days=[],
                    start_row=1,
                    end_row=sheet_rows[sheet_name],
                    raw_text=f"worksheet-as-page:{sheet_name}",
                )
            )
    return segments


def _semantic_records(report: ParsedReport) -> list[dict]:
    result = []
    for record in report.records:
        item = {field: record.fields.get(field) for field in CANONICAL_FIELD_ORDER}
        if record.service_day is not None:
            item["service_day"] = record.service_day.isoformat()
        result.append(item)
    return result


def _meta_value(report: ParsedReport, key: str) -> str | None:
    entry = report.meta.get(key)
    if not entry:
        return None
    value = entry.get("value")
    return cell_text(value) or None


def evaluate_coverage(report: ParsedReport) -> CoverageProof:
    proof = report.coverage
    segments = extract_segments(report)
    proof.segments = segments
    proof.segment_count = len(segments)

    signer = _meta_value(report, "signer")
    token = _meta_value(report, "signature")
    if signer and norm_key(signer) in PLACEHOLDER_SIGNATURES:
        signer = None
    if token and norm_key(token) in PLACEHOLDER_SIGNATURES:
        token = None
    proof.signer = signer
    proof.signature_token = token
    proof.signed = bool(signer or token)

    if token and HEX_DIGEST_RE.match(token.strip()):
        proof.digest_marker = token.strip().lower()
        actual = canonical_record_digest(_semantic_records(report))
        proof.digest_verified = actual == proof.digest_marker

    declared_days: set[dt.date] = set()
    coverage_text = _meta_value(report, "coverage_text")
    if coverage_text:
        declared_days.update(expand_coverage_days(coverage_text))
    for segment in segments:
        declared_days.update(segment.declared_days)
    proof.declared_days = sorted(declared_days)
    proof.has_coverage_dates = bool(declared_days)

    page_count_text = _meta_value(report, "page_count")
    if page_count_text:
        match = re.search(r"\d+", page_count_text)
        if match:
            proof.declared_page_count = int(match.group(0))

    proof.boundary_complete = bool(segments) and all(
        segment.start_row is not None or segment.end_row is not None
        for segment in segments
    )
    proof.first_page_blank = len(report.records) == 0

    reasons: list[str] = []
    if not report.parse_ok:
        reasons.append("unreadable_workbook")
    if not proof.signed:
        reasons.append("missing_signature")
    if not proof.has_coverage_dates:
        reasons.append("missing_coverage_dates")
    if not segments:
        reasons.append("missing_page_segments")
    elif not proof.boundary_complete:
        reasons.append("incomplete_page_boundaries")
    if proof.first_page_blank:
        reasons.append("blank_first_page")
    if proof.digest_verified is False:
        reasons.append("content_digest_mismatch")
    if proof.declared_page_count is not None and proof.segment_count < proof.declared_page_count:
        reasons.append("declared_page_count_short")

    proof.reasons = reasons
    proof.complete = not reasons
    return proof


def coverage_scope_days(report: ParsedReport) -> list[dt.date]:
    """Days this report is allowed to swap: declared coverage, else record days."""
    days = list(report.coverage.declared_days)
    if not days:
        days = sorted({record.service_day for record in report.records if record.service_day})
    return days
