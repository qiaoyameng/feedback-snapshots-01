"""Content-addressed, reproducible release storage and exports."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from .compare import COMPARISON_COLUMNS, build_daily_report
from .model import ReportError


def canonical_json(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        default=str,
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_json(value: Any) -> str:
    return sha256_bytes(canonical_json(value).encode("utf-8"))


def _fsync_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def _read_json(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError as exc:
        raise ReportError(f"file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ReportError(f"not valid JSON: {path}") from exc


def _read_object(path: Path) -> Dict[str, Any]:
    value = _read_json(path)
    if not isinstance(value, dict):
        raise ReportError(f"expected a JSON object: {path}")
    return value


def _validate_release_id(release_id: str) -> str:
    if not isinstance(release_id, str) or not release_id.strip():
        raise ReportError("release_id must be a non-empty string")
    if any(char in release_id for char in "/\\\0"):
        raise ReportError("release_id must not contain path separators")
    if release_id in (".", ".."):
        raise ReportError("release_id is not a valid directory name")
    return release_id


RELEASE_LAYOUT = (
    "release.json",
    "report.json",
    "daily.csv",
    "detail.csv",
    "raw_captures.json",
)


def _statements_csv(rows: Sequence[Mapping[str, Any]]) -> bytes:
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    columns = [
        "record_id",
        "shift",
        "shift_position",
        "night",
        "category",
        "window",
        "treatment_line",
        "line",
        "jobs",
        "timeouts",
        "rate",
        "control_jobs",
        "control_timeouts",
        "control_rate",
        "difference_pp",
        "relative_change",
        "status",
        "publishable",
        "stage",
        "capture_ids",
    ]
    writer.writerow(columns)
    for row in rows:
        values = []
        for column in columns:
            value = row.get(column, "")
            if isinstance(value, (list, tuple)):
                value = ";".join(str(item) for item in value)
            elif value is None:
                value = ""
            values.append(value)
        writer.writerow(values)
    return output.getvalue().encode("utf-8")


def _detail_csv(rows: Sequence[Mapping[str, Any]]) -> bytes:
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    columns = list(COMPARISON_COLUMNS)
    writer.writerow(columns)
    for row in rows:
        values = []
        for column in columns:
            value = row.get(column)
            if isinstance(value, (list, tuple)):
                value = ";".join(str(item) for item in value)
            elif isinstance(value, dict):
                value = canonical_json(value)
            elif value is None:
                value = ""
            values.append(value)
        writer.writerow(values)
    return output.getvalue().encode("utf-8")


def _daily_csv(report: Mapping[str, Any]) -> bytes:
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow([
        "record_id",
        "shift",
        "shift_position",
        "night",
        "category",
        "window",
        "treatment_line",
        "line",
        "jobs",
        "timeouts",
        "rate",
        "control_lines",
        "control_jobs",
        "control_timeouts",
        "control_rate",
        "difference_pp",
        "relative_change",
        "status",
        "publishable",
        "evidence_claim",
        "stage",
        "capture_ids",
    ])
    for row in report["comparisons"]:
        writer.writerow([
            row["record_id"],
            row["shift"],
            row["shift_position"],
            row["night"],
            row["category"],
            row["window"],
            row["treatment_line"],
            row["line"],
            row["jobs"],
            row["timeouts"],
            _csv_value(row["rate"]),
            ";".join(row["control_lines"]),
            row["control_jobs"],
            row["control_timeouts"],
            _csv_value(row["control_rate"]),
            _csv_value(row["difference_pp"]),
            _csv_value(row["relative_change"]),
            row["status"],
            row["publishable"],
            row["evidence_claim"],
            row["stage"],
            ";".join(row["capture_ids"]),
        ])
    return output.getvalue().encode("utf-8")


def _csv_value(value: Optional[float]) -> Any:
    if value is None:
        return ""
    return value


def _manifest_entries(
    files: Mapping[str, bytes],
) -> Dict[str, Dict[str, Any]]:
    return {
        name: {
            "sha256": sha256_bytes(data),
            "bytes": len(data),
        }
        for name, data in files.items()
    }


def _input_manifest(report: Mapping[str, Any]) -> Dict[str, Any]:
    raw = report["capture_audit"]
    effective = report["effective_captures"]
    comparisons = report["comparisons"]
    return {
        "raw_capture_count": len(raw),
        "effective_capture_count": len(effective),
        "comparison_count": len(comparisons),
        "publishable_count": len(report["publication"][
            "publishable_comparison_ids"
        ]),
        "confirmed_change_count": len([
            row for row in comparisons
            if row["evidence_claim"] == "confirmed_change"
        ]),
        "not_established_count": len([
            row for row in comparisons
            if row["evidence_claim"] == "not_established"
        ]),
        "blocked_count": len(report["publication"]["blocked_comparison_ids"]),
        "raw_capture_digest": sha256_json([
            {
                "capture_id": row["capture_id"],
                "included": row["included"],
                "reason": row["reason"],
            }
            for row in raw
        ]),
        "effective_capture_digest": sha256_json(effective),
        "comparison_digest": sha256_json([
            {
                "record_id": row["record_id"],
                "status": row["status"],
                "publishable": row["publishable"],
                "capture_ids": row["capture_ids"],
                "calculation": row["calculation"],
            }
            for row in comparisons
        ]),
    }


def save_release(
    releases_dir: str | os.PathLike[str],
    release_id: str,
    captures: Iterable[Any],
    schedule: Any,
    policy: Any,
    generated_at: Optional[Any] = None,
    note: str = "",
    replace: bool = False,
) -> Dict[str, Any]:
    """Persist one release without changing any earlier release.

    Each release directory contains a manifest and its report, daily export,
    detail export, and raw capture export. All file hashes are recorded before
    the manifest is written, and an existing release is never overwritten
    unless ``replace=True`` is passed explicitly.
    """
    release_id = _validate_release_id(release_id)
    root = Path(releases_dir)
    release_path = root / release_id
    if release_path.exists() and not replace:
        raise ReportError(
            f"release {release_id!r} already exists; releases are immutable"
        )

    report = build_daily_report(
        release_id=release_id,
        captures=captures,
        schedule=schedule,
        policy=policy,
        generated_at=generated_at,
        note=note,
    )

    report_bytes = canonical_json(report).encode("utf-8")
    daily_bytes = _daily_csv(report)
    detail_bytes = _detail_csv(report["detail_rows"])
    raw_bytes = canonical_json(report["capture_audit"]).encode("utf-8")

    files = {
        "report.json": report_bytes,
        "daily.csv": daily_bytes,
        "detail.csv": detail_bytes,
        "raw_captures.json": raw_bytes,
    }
    manifest = {
        "schema": "shift_reports.release.v1",
        "release_id": release_id,
        "generated_at": report["generated_at"],
        "note": note,
        "schedule_digest": sha256_json(report["schedule"]),
        "policy_digest": sha256_json(report["policy"]),
        "input_manifest": _input_manifest(report),
        "files": _manifest_entries(files),
        "layout": list(RELEASE_LAYOUT),
    }

    if release_path.exists():
        # A replace is a new release with the same id only when asked for.
        # Remove only the files this module owns.
        for name in RELEASE_LAYOUT:
            target = release_path / name
            if target.exists():
                target.unlink()

    for name, data in files.items():
        _fsync_write(release_path / name, data)
    _fsync_write(
        release_path / "release.json",
        canonical_json(manifest).encode("utf-8"),
    )
    return manifest


def open_release(
    releases_dir: str | os.PathLike[str], release_id: str
) -> Dict[str, Any]:
    """Load and verify one release independently of any other release."""
    release_id = _validate_release_id(release_id)
    release_path = Path(releases_dir) / release_id
    manifest = _read_object(release_path / "release.json")
    if manifest.get("schema") != "shift_reports.release.v1":
        raise ReportError("unsupported release schema")
    if manifest.get("release_id") != release_id:
        raise ReportError("release id does not match its directory")

    for name, entry in manifest["files"].items():
        path = release_path / name
        try:
            data = path.read_bytes()
        except FileNotFoundError as exc:
            raise ReportError(f"release file missing: {name}") from exc
        if sha256_bytes(data) != entry["sha256"]:
            raise ReportError(f"release file digest mismatch: {name}")

    report = _read_object(release_path / "report.json")
    return {
        "manifest": manifest,
        "report": report,
        "daily_csv": (release_path / "daily.csv").read_text(encoding="utf-8"),
        "detail_csv": (release_path / "detail.csv").read_text(
            encoding="utf-8"
        ),
        "raw_captures": _read_json(release_path / "raw_captures.json"),
    }


def list_releases(
    releases_dir: str | os.PathLike[str]
) -> List[Dict[str, Any]]:
    root = Path(releases_dir)
    if not root.exists():
        return []
    result = []
    for path in sorted(root.iterdir()):
        if not path.is_dir():
            continue
        manifest_path = path / "release.json"
        if not manifest_path.exists():
            continue
        manifest = _read_object(manifest_path)
        result.append({
            "release_id": manifest.get("release_id", path.name),
            "generated_at": manifest.get("generated_at"),
            "note": manifest.get("note", ""),
            "input_manifest": manifest.get("input_manifest", {}),
        })
    return result


def verify_release(
    releases_dir: str | os.PathLike[str], release_id: str
) -> Dict[str, Any]:
    """Re-open a release and verify each row against its recorded inputs."""
    opened = open_release(releases_dir, release_id)
    report = opened["report"]
    manifest = opened["manifest"]
    problems: List[str] = []

    raw_ids = {row["capture_id"] for row in report["capture_audit"]}
    active_ids = {
        row["capture_id"] for row in report["capture_audit"] if row["included"]
    }
    effective_ids = {
        capture_id
        for capture in report["effective_captures"]
        for capture_id in capture["capture_id"].split("+")
    }
    if active_ids != effective_ids:
        problems.append(
            "effective captures do not trace to exactly the included raw captures"
        )

    detail_by_id: Dict[str, Dict[str, Any]] = {}
    for row in report["detail_rows"]:
        if row["record_id"] in detail_by_id:
            problems.append(f"duplicate detail record {row['record_id']!r}")
        detail_by_id[row["record_id"]] = row

    for row in report["comparisons"]:
        detail = detail_by_id.get(row["record_id"])
        if detail is None:
            problems.append(f"comparison missing detail row {row['record_id']!r}")
            continue
        if detail.get("calculation") != row.get("calculation"):
            problems.append(
                f"calculation mismatch for {row['record_id']!r}"
            )
        if list(detail.get("capture_ids", [])) != list(row.get("capture_ids", [])):
            problems.append(
                f"capture reference mismatch for {row['record_id']!r}"
            )
        for capture_id in row["capture_ids"]:
            if capture_id not in raw_ids:
                problems.append(
                    f"{row['record_id']!r} references unknown capture "
                    f"{capture_id!r}"
                )
        if row["publishable"] and row["status"] != "comparable":
            problems.append(
                f"{row['record_id']!r} is publishable but not comparable"
            )

    if manifest.get("input_manifest", {}).get("comparison_digest") != sha256_json([
        {
            "record_id": row["record_id"],
            "status": row["status"],
            "publishable": row["publishable"],
            "capture_ids": row["capture_ids"],
            "calculation": row["calculation"],
        }
        for row in report["comparisons"]
    ]):
        problems.append("comparison digest does not match report contents")

    return {
        "release_id": release_id,
        "ok": not problems,
        "problems": problems,
        "manifest": manifest,
    }


def export_release(
    releases_dir: str | os.PathLike[str],
    release_id: str,
    output_dir: str | os.PathLike[str],
) -> List[str]:
    """Write a standalone copy of a release's exports."""
    opened = open_release(releases_dir, release_id)
    root = Path(output_dir)
    written = []
    for name in ("report.json", "daily.csv", "detail.csv", "raw_captures.json"):
        source = Path(releases_dir) / release_id / name
        target = root / f"{release_id}-{name}"
        _fsync_write(target, source.read_bytes())
        written.append(str(target))
    _fsync_write(
        root / f"{release_id}-release.json",
        canonical_json(opened["manifest"]).encode("utf-8"),
    )
    written.append(str(root / f"{release_id}-release.json"))
    return written
