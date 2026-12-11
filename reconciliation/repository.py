"""File-backed repository for independently openable report versions.

Storage layout under ``root``::

    versions/<version_id>.json      committed, immutable report editions
    index.json                      ordered committed version ids
    staging/<staging_id>.json       fully staged but not committed snapshots
    ledger.json                     idempotency keys for committed builds

A staged save is published with an atomic ``os.replace``.  Aborting removes the
staged file; an interruption leaves it behind and :meth:`recover` quarantines
such leftovers without ever publishing them as report versions.  Re-committing
the same idempotency key is a no-op, so recovery cannot confirm the third
confirmation or the discrepancy twice.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .ledger import IdempotencyLedger
from .model import LineResult, ReportVersion


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@dataclass(frozen=True)
class VersionSummary:
    version_id: str
    title: str
    kind: str
    created_at: str
    content_hash: str
    path: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "version_id": self.version_id,
            "title": self.title,
            "kind": self.kind,
            "created_at": self.created_at,
            "content_hash": self.content_hash,
            "path": self.path,
        }


@dataclass(frozen=True)
class RecoveryResult:
    committed: tuple[str, ...]
    quarantined_staging: tuple[str, ...]
    ledger_events: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "committed": list(self.committed),
            "quarantined_staging": list(self.quarantined_staging),
            "ledger_events": list(self.ledger_events),
        }


class VersionRepository:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.versions_dir = self.root / "versions"
        self.staging_dir = self.root / "staging"
        self.quarantine_dir = self.staging_dir / "abandoned"
        self.index_path = self.root / "index.json"
        self.ledger = IdempotencyLedger(self.root / "ledger.json")
        self.versions_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        if not self.index_path.exists():
            _atomic_write_json(self.index_path, {"version_ids": []})

    # ------------------------------------------------------------------ index
    def _read_index(self) -> list[str]:
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return []
        return list(data.get("version_ids", []))

    def _write_index(self, version_ids: list[str]) -> None:
        _atomic_write_json(self.index_path, {"version_ids": version_ids})

    def version_path(self, version_id: str) -> Path:
        return self.versions_dir / f"{version_id}.json"

    # ------------------------------------------------------------- committed
    def save_version(
        self,
        report: ReportVersion,
        *,
        idempotency_key: str | None = None,
    ) -> tuple[ReportVersion, bool]:
        """Persist a report atomically.

        Returns ``(report, newly_committed)``.  Replaying the same
        ``idempotency_key`` returns the stored report without rewriting it.
        """
        if idempotency_key is not None and self.ledger.was_applied(idempotency_key):
            existing = self.open_version(self._ledger_reference(idempotency_key))
            return existing, False

        path = self.version_path(report.version_id)
        if path.exists():
            existing = ReportVersion.from_dict(json.loads(path.read_text(encoding="utf-8")))
            if existing.content_hash() != report.content_hash():
                raise ValueError(
                    f"report version {report.version_id!r} already exists with different content"
                )
            if idempotency_key is not None:
                self.ledger.record(idempotency_key, reference=report.version_id)
            return existing, False

        _atomic_write_json(path, report.to_dict())
        index = self._read_index()
        if report.version_id not in index:
            index.append(report.version_id)
            self._write_index(index)
        if idempotency_key is not None:
            self.ledger.record(idempotency_key, reference=report.version_id)
        return report, True

    def _ledger_reference(self, event_id: str) -> str:
        entry = self.ledger._applied.get(event_id, {})  # noqa: SLF001
        return str(entry.get("reference") or event_id)

    def open_version(self, version_id: str) -> ReportVersion:
        path = self.version_path(version_id)
        data = json.loads(path.read_text(encoding="utf-8"))
        return ReportVersion.from_dict(data)

    def list_versions(self) -> list[VersionSummary]:
        summaries: list[VersionSummary] = []
        for version_id in self._read_index():
            path = self.version_path(version_id)
            if not path.exists():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            summaries.append(
                VersionSummary(
                    version_id=data["version_id"],
                    title=data.get("title", version_id),
                    kind=data.get("kind", "report"),
                    created_at=data.get("created_at", ""),
                    content_hash=data.get("content_hash", ""),
                    path=str(path),
                )
            )
        return summaries

    def all_versions(self) -> list[ReportVersion]:
        return [self.open_version(item.version_id) for item in self.list_versions()]

    def has_version(self, version_id: str) -> bool:
        return self.version_path(version_id).exists()

    # --------------------------------------------------------------- staging
    def stage(self, report: ReportVersion) -> str:
        """Write a complete staged snapshot without publishing it."""
        staging_id = f"stage-{report.version_id}-{datetime.now(timezone.utc).strftime('%H%M%S%f')}"
        staged_path = self.staging_dir / f"{staging_id}.json"
        _atomic_write_json(staged_path, report.to_dict())
        meta = {
            "staging_id": staging_id,
            "report_id": report.version_id,
            "created_at": _utc_now_iso(),
            "state": "staged",
        }
        _atomic_write_json(self.staging_dir / f"{staging_id}.meta.json", meta)
        return staging_id

    def staged_path(self, staging_id: str) -> Path:
        return self.staging_dir / f"{staging_id}.json"

    def open_staged(self, staging_id: str) -> ReportVersion:
        return ReportVersion.from_dict(
            json.loads(self.staged_path(staging_id).read_text(encoding="utf-8"))
        )

    def commit_staging(self, staging_id: str, *, idempotency_key: str | None = None) -> ReportVersion:
        report = self.open_staged(staging_id)
        committed, _ = self.save_version(report, idempotency_key=idempotency_key)
        self._remove_staging_files(staging_id)
        return committed

    def abort_staging(self, staging_id: str) -> None:
        self._remove_staging_files(staging_id)

    def _remove_staging_files(self, staging_id: str) -> None:
        for suffix in (".json", ".meta.json"):
            path = self.staging_dir / f"{staging_id}{suffix}"
            try:
                path.unlink()
            except FileNotFoundError:
                pass

    def list_staging(self) -> list[str]:
        return sorted(
            path.name[: -len(".meta.json")]
            for path in self.staging_dir.glob("*.meta.json")
        )

    # -------------------------------------------------------------- recovery
    def recover(self) -> RecoveryResult:
        """Recover after interruption.

        Committed versions are re-readable and the ledger is retained.  Every
        leftover staged snapshot is quarantined (never silently published).
        """
        committed = tuple(item.version_id for item in self.list_versions())
        quarantined: list[str] = []
        self.quarantine_dir.mkdir(parents=True, exist_ok=True)
        for staging_id in self.list_staging():
            for filename in (f"{staging_id}.json", f"{staging_id}.meta.json"):
                source = self.staging_dir / filename
                if source.exists():
                    shutil.move(str(source), str(self.quarantine_dir / filename))
            quarantined.append(staging_id)
        return RecoveryResult(
            committed=committed,
            quarantined_staging=tuple(quarantined),
            ledger_events=self.ledger.applied_ids(),
        )

    # ----------------------------------------------------- relationship view
    def coverage_relationship(self, version_id: str) -> dict[str, Any]:
        """Return each line's totals against the paper edition it adopted."""
        report = self.open_version(version_id)
        editions = {edition.edition_id: edition for edition in report.paper_editions}
        lines: list[dict[str, Any]] = []
        for line in report.lines:
            edition = editions.get(line.paper_edition_id) if line.paper_edition_id else None
            lines.append(
                {
                    "scope": line.scope,
                    "scope_label": line.scope_label,
                    "status": line.status.value,
                    "status_zh": line.status_zh,
                    "paper_edition_id": line.paper_edition_id,
                    "paper_slip_id": edition.slip_id if edition else None,
                    "paper_slip_name": edition.slip_name if edition else None,
                    "window": edition.window.to_dict() if edition else None,
                    "paper_total": line.paper_total,
                    "actual": line.actual,
                    "pending": line.pending,
                    "arithmetic_gap": line.arithmetic_gap,
                    "conflict_delta": line.conflict_delta,
                    "uncovered_keys": list(line.uncovered_keys),
                    "counted_keys": [item.key for item in line.counted],
                    "excluded": [item.to_dict() for item in line.excluded],
                }
            )
        return {
            "version_id": report.version_id,
            "title": report.title,
            "kind": report.kind,
            "created_at": report.created_at,
            "provenance": report.provenance.to_dict() if report.provenance else None,
            "lines": lines,
            "overlap": report.overlap.to_dict() if report.overlap else None,
        }
