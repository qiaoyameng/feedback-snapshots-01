"""The three-column archive view and its CSV spelling."""

from __future__ import annotations

import csv
import io
from typing import Any

LABELS = {
    "en": {
        "origin_no": "origin_no",
        "run_no": "run_no",
        "measured_value": "measured_value",
    },
    "zh": {"origin_no": "原票号", "run_no": "测次号", "measured_value": "测量值"},
}


def columns(labels: str = "en") -> tuple[str, str, str]:
    """Return the three archive column names in the requested language."""

    try:
        mapping = LABELS[labels]
    except KeyError as exc:
        raise ValueError(f"unknown label set: {labels!r}") from exc
    return (mapping["origin_no"], mapping["run_no"], mapping["measured_value"])


def render_rows(release: Any, labels: str = "en") -> list[dict[str, Any]]:
    """Return one dict per row, with exactly the three archive columns."""

    origin, run, value = columns(labels)
    return [
        {origin: row.origin_no, run: row.run_no, value: row.measured_value}
        for row in release.rows
    ]


def render_csv(release: Any, labels: str = "zh") -> str:
    """Render a release as CSV with a header and only the three columns."""

    origin, run, value = columns(labels)
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow([origin, run, value])
    for row in release.rows:
        writer.writerow([row.origin_no, row.run_no, row.measured_value])
    return buffer.getvalue()
