"""Atomic, versioned storage for pivot reports.

A version directory is fully written in a private staging directory and only
then renamed into place.  The ``current`` pointer for a report date is updated
after the rename.  Consequently a reader can never observe a half-written
version, and a failed recomputation leaves the previously issued version
untouched.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass
from typing import Any, Iterable

from .model import Metric, Transaction


def _atomic_write_json(path: os.PathLike | str, data: Any) -> None:
    path = os.fspath(path)
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _read_json(path: os.PathLike | str) -> Any:
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


@dataclass(frozen=True)
class Version:
    """A read-only handle to one issued version."""

    store: "VersionStore"
    version_id: str
    report_date: str
    number: int
    manifest: dict[str, Any]

    @property
    def path(self) -> str:
        return os.path.join(self.store.root, "versions", self.version_id)

    @property
    def previous_version_id(self) -> str | None:
        return self.manifest.get("previous_version_id")

    @property
    def issued_at(self) -> float:
        return float(self.manifest.get("issued_at", 0.0))

    @property
    def transactions(self) -> tuple[Transaction, ...]:
        return tuple(
            Transaction.from_json(item) for item in self.manifest["transactions"]
        )

    @property
    def grid(self) -> dict[str, list[str]]:
        return dict(self.manifest.get("grid") or {"regions": [], "expense_types": [], "cells": []})

    @property
    def cache_report(self) -> dict[str, Any]:
        return _read_json(os.path.join(self.path, "cache_report.json"))

    @property
    def scope(self) -> dict[str, Any]:
        return _read_json(os.path.join(self.path, "scope.json"))

    @property
    def delta(self) -> dict[str, Any]:
        filename = self.manifest.get("delta_file")
        if not filename:
            return {"from_version": None, "to_version": self.version_id}
        return _read_json(os.path.join(self.path, filename))

    def metric_entries(self) -> dict[str, dict[str, Any]]:
        return dict(self.manifest["metrics"])

    def all_values(self) -> dict[str, dict[str, Any]]:
        """Read every metric value independently."""
        return {
            label: self.value(label) for label in self.manifest["metrics"]
        }

    def metric_info(self, metric: Metric | str) -> dict[str, Any] | None:
        label = metric.label if isinstance(metric, Metric) else str(metric)
        return self.manifest["metrics"].get(label)

    def value(self, metric: Metric | str) -> dict[str, Any]:
        """Read one metric value independently of all others.

        Only the file for the requested metric is opened.  This makes values
        retrievable one by one even if a caller is interested in a single
        cell or subtotal.
        """
        info = self.metric_info(metric)
        if info is None:
            label = metric.label if isinstance(metric, Metric) else str(metric)
            raise KeyError(f"Metric {label!r} is not part of version {self.version_id}")
        return _read_json(os.path.join(self.path, "metrics", info["slug"] + ".json"))

    def cells(self) -> dict[str, dict[str, Any]]:
        return {
            label: self.value(label)
            for label, info in self.manifest["metrics"].items()
            if info["kind"] == "cell"
        }

    def subtotals(self) -> dict[str, dict[str, Any]]:
        return {
            label: self.value(label)
            for label, info in self.manifest["metrics"].items()
            if info["kind"] in {"region", "type", "grand"}
        }

    def pivot(self) -> dict[str, dict[str, dict[str, Any]]]:
        """Return the region/expense-type pivot as nested dictionaries."""
        pivot: dict[str, dict[str, dict[str, Any]]] = {}
        for payload in self.cells().values():
            region = payload["region"]
            expense_type = payload["expense_type"]
            pivot.setdefault(region, {})[expense_type] = payload
        return pivot

    def to_json(self) -> dict[str, Any]:
        return {
            "version_id": self.version_id,
            "report_date": self.report_date,
            "number": self.number,
            "previous_version_id": self.previous_version_id,
            "issued_at": self.issued_at,
            "counts": self.manifest.get("counts", {}),
        }


class VersionStore:
    """Filesystem layout::

        <root>/versions/<version_id>/manifest.json
        <root>/versions/<version_id>/metrics/<slug>.json
        <root>/versions/<version_id>/scope.json
        <root>/versions/<version_id>/cache_report.json
        <root>/versions/<version_id>/delta.json
        <root>/current/<report_date>.json

    Attempts that did not publish are kept under ``<root>/attempts`` for
    audit, but no current pointer ever references them.
    """

    def __init__(self, root: os.PathLike | str) -> None:
        self.root = os.fspath(root)
        os.makedirs(os.path.join(self.root, "versions"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "current"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "attempts"), exist_ok=True)

    # -- queries -----------------------------------------------------------
    def version_path(self, version_id: str) -> str:
        return os.path.join(self.root, "versions", version_id)

    def exists(self, version_id: str) -> bool:
        return os.path.exists(os.path.join(self.version_path(version_id), "manifest.json"))

    def list_version_ids(self) -> list[str]:
        ids = []
        versions_dir = os.path.join(self.root, "versions")
        for name in os.listdir(versions_dir):
            if os.path.exists(os.path.join(versions_dir, name, "manifest.json")):
                ids.append(name)
        return sorted(ids, key=self._sort_key)

    def _sort_key(self, version_id: str) -> tuple[str, int]:
        version = self.load(version_id)
        return (version.report_date, version.number)

    def load(self, version_id: str) -> Version:
        path = os.path.join(self.version_path(version_id), "manifest.json")
        if not os.path.exists(path):
            raise KeyError(f"Unknown version {version_id!r}")
        manifest = _read_json(path)
        return Version(
            store=self,
            version_id=version_id,
            report_date=manifest["report_date"],
            number=int(manifest["number"]),
            manifest=manifest,
        )

    def current_id(self, report_date: str | None = None) -> str | None:
        if report_date is not None:
            pointer = os.path.join(self.root, "current", f"{report_date}.json")
            if not os.path.exists(pointer):
                return None
            return _read_json(pointer)["version_id"]
        versions = self.list_version_ids()
        return versions[-1] if versions else None

    def current(self, report_date: str | None = None) -> Version | None:
        version_id = self.current_id(report_date)
        return None if version_id is None else self.load(version_id)

    def latest_for_date(self, report_date: str) -> Version | None:
        candidates = []
        for version_id in self.list_version_ids():
            version = self.load(version_id)
            if version.report_date == report_date:
                candidates.append(version)
        return max(candidates, key=lambda version: version.number) if candidates else None

    def latest(self) -> Version | None:
        ids = self.list_version_ids()
        return self.load(ids[-1]) if ids else None

    def latest_previous_for(self, report_date: str) -> Version | None:
        """Latest issued version to use as the baseline for a new report."""
        return self.latest_for_date(report_date) or self.latest()

    # -- mutation ----------------------------------------------------------
    def next_number(self, report_date: str) -> int:
        latest = self.latest_for_date(report_date)
        return 1 if latest is None else latest.number + 1

    def make_version_id(self, report_date: str, number: int) -> str:
        return f"{report_date}-v{number}"

    def publish(
        self,
        *,
        report_date: str,
        number: int,
        previous_version_id: str | None,
        transactions: Iterable[Transaction],
        values: dict[Metric, dict[str, Any]],
        scope: dict[str, Any],
        cache_report: dict[str, Any],
        delta: dict[str, Any],
        grid: dict[str, Any] | None = None,
        issued_at: float | None = None,
    ) -> Version:
        transaction_list = tuple(transactions)
        version_id = self.make_version_id(report_date, number)
        final_path = self.version_path(version_id)
        if os.path.exists(final_path):
            raise FileExistsError(f"Version {version_id!r} already exists")

        staging = tempfile.mkdtemp(prefix=f".staging-{uuid.uuid4().hex}-", dir=os.path.join(self.root, "versions"))
        try:
            if grid is None:
                grid = {"regions": [], "expense_types": [], "cells": []}
            metric_manifest = {}
            metrics_dir = os.path.join(staging, "metrics")
            os.makedirs(metrics_dir, exist_ok=True)
            for metric, payload in values.items():
                slug = metric.slug
                _atomic_write_json(os.path.join(metrics_dir, slug + ".json"), payload)
                metric_manifest[metric.label] = {
                    "slug": slug,
                    "kind": metric.kind,
                    "region": metric.region,
                    "expense_type": metric.expense_type,
                    "amount": payload["amount"],
                    "state": payload.get("state"),
                }

            _atomic_write_json(os.path.join(staging, "scope.json"), scope)
            _atomic_write_json(os.path.join(staging, "cache_report.json"), cache_report)
            _atomic_write_json(os.path.join(staging, "delta.json"), delta)

            manifest = {
                "version_id": version_id,
                "report_date": report_date,
                "number": number,
                "previous_version_id": previous_version_id,
                "issued_at": time.time() if issued_at is None else issued_at,
                "grid": grid,
                "transactions": [
                    transaction.to_json() for transaction in transaction_list
                ],
                "metrics": metric_manifest,
                "delta_file": "delta.json",
                "counts": {
                    "transactions": len(transaction_list),
                    "cells": sum(1 for metric in values if metric.kind == "cell"),
                    "subtotals": sum(1 for metric in values if metric.kind != "cell"),
                },
            }
            _atomic_write_json(os.path.join(staging, "manifest.json"), manifest)

            # A complete version becomes visible in one filesystem operation.
            os.replace(staging, final_path)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise

        pointer = os.path.join(self.root, "current", f"{report_date}.json")
        _atomic_write_json(
            pointer,
            {"version_id": version_id, "updated_at": time.time()},
        )
        return self.load(version_id)

    def record_failure(self, *, report_date: str, number: int, payload: dict[str, Any]) -> str:
        attempt_id = f"{report_date}-v{number}-{uuid.uuid4().hex[:10]}"
        path = os.path.join(self.root, "attempts", attempt_id)
        os.makedirs(path, exist_ok=True)
        _atomic_write_json(os.path.join(path, "failure.json"), payload)
        return attempt_id

    def load_failure(self, attempt_id: str) -> dict[str, Any]:
        return _read_json(os.path.join(self.root, "attempts", attempt_id, "failure.json"))

    def list_failures(self) -> list[str]:
        attempts = os.path.join(self.root, "attempts")
        return sorted(
            name
            for name in os.listdir(attempts)
            if os.path.exists(os.path.join(attempts, name, "failure.json"))
        )
