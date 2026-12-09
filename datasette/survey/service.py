"""High-level survey reporting service.

``SurveyService`` is the recommended entry point for tests, verification
probes and scripts.  It ties :class:`~datasette.survey.store.SurveyStore`
(persistence and frozen snapshots) to the pure engine.

Typical flow::

    service = SurveyService.in_memory()
    service.add_archive("arc-1", seq=1, frame=[...], ballots=[...])
    service.add_archive("arc-2", seq=2, frame=[...], ballots=[...])
    release = service.issue_release(release_id="v1", label="归档签发")
    north = service.region_report("v1", "north")
    page = service.observations_page("v1", "north", page=1, page_size=10)
    csv_text = service.export_observations_csv("v1", "north")

Every read is pinned to a release id; issuing a later release never mutates
an earlier one.
"""

from __future__ import annotations

import csv
import io
import json
from typing import Any, Iterable

from .engine import (
    Ballot,
    FrameRow,
    build_release_computation,
)
from .quantile import normalize_number
from .store import SurveyStore, SurveyStoreError, utc_now_iso

DEFAULT_PERIOD = "current"


class SurveyNotFound(SurveyStoreError):
    """A release or region does not exist."""


class SurveyService:
    def __init__(self, store: SurveyStore | None = None, *, path: str | None = None) -> None:
        if store is not None and path is not None:
            raise ValueError("pass either store= or path=, not both")
        self.store = store if store is not None else SurveyStore(path or ":memory:")

    @classmethod
    def in_memory(cls) -> "SurveyService":
        return cls(SurveyStore(":memory:"))

    @classmethod
    def at_path(cls, path: str) -> "SurveyService":
        return cls(SurveyStore(path))

    def close(self) -> None:
        self.store.close()

    # ------------------------------------------------------------- ingestion

    def put_batch(
        self,
        batch_id: str,
        *,
        kind: str,
        seq: int,
        period_id: str = DEFAULT_PERIOD,
        label: str | None = None,
        received_at: str | None = None,
        frame: Iterable[FrameRow | dict[str, Any]] = (),
        ballots: Iterable[Ballot | dict[str, Any]] = (),
        region_labels: dict[str, str] | None = None,
    ) -> None:
        frame_rows = [as_frame_row(row, batch_id) for row in frame]
        ballot_rows = [as_ballot(row, batch_id) for row in ballots]
        if region_labels:
            current = self.store.get_region_labels(period_id)
            current.update(region_labels)
            self.store.set_region_labels(period_id, current)
        self.store.put_batch(
            batch_id,
            period_id=period_id,
            kind=kind,
            seq=seq,
            label=label,
            received_at=received_at,
            frame=frame_rows,
            ballots=ballot_rows,
        )

    def add_archive(self, batch_id: str, **kwargs: Any) -> None:
        kwargs.setdefault("kind", "archive")
        self.put_batch(batch_id, **kwargs)

    def add_supplement(self, batch_id: str, **kwargs: Any) -> None:
        kwargs.setdefault("kind", "supplement")
        self.put_batch(batch_id, **kwargs)

    def register_region_labels(self, labels: dict[str, str], period_id: str = DEFAULT_PERIOD) -> None:
        current = self.store.get_region_labels(period_id)
        current.update(labels)
        self.store.set_region_labels(period_id, current)

    # -------------------------------------------------------------- releases

    def issue_release(
        self,
        *,
        release_id: str | None = None,
        period_id: str = DEFAULT_PERIOD,
        label: str | None = None,
        issued_at: str | None = None,
        idempotency_key: str | None = None,
        batch_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Compute the batch-wide report and freeze it as a new release."""
        if idempotency_key:
            existing = self.store.find_release_by_idempotency_key(idempotency_key)
            if existing is not None:
                return self.get_release(existing["release_id"])

        batches = self.store.list_batches(period_id)
        if not batches:
            raise SurveyStoreError(f"no survey batches registered for period {period_id!r}")
        if batch_ids is not None:
            wanted = set(batch_ids)
            batches = [batch for batch in batches if batch["batch_id"] in wanted]
            if not batches:
                raise SurveyStoreError(f"none of the requested batches exist: {batch_ids}")

        frame_rows = self.store.load_frame(period_id)
        ballot_rows = self.store.load_ballots(period_id)
        if batch_ids is not None:
            wanted = set(batch_ids)
            frame_rows = [row for row in frame_rows if row.batch_id in wanted]
            ballot_rows = [row for row in ballot_rows if row.batch_id in wanted]

        region_labels = self.store.get_region_labels(period_id)
        computation = build_release_computation(frame_rows, ballot_rows, region_labels=region_labels)
        resolutions = computation["resolutions"]

        version_no = self.store.next_version_no(period_id)
        final_release_id = self.store.new_release_id(period_id, version_no, release_id)
        timestamp = issued_at or utc_now_iso()
        fingerprint = self.store.input_fingerprint(period_id)

        person_rows: list[dict[str, Any]] = []
        for person_id, resolution in resolutions.items():
            person_rows.append(
                {
                    "person_id": person_id,
                    "region_id": resolution.effective_region or resolution.frame_region or "",
                    "frame_region_id": resolution.frame_region,
                    "status": resolution.status,
                    "value": resolution.value,
                    "weight": resolution.weight,
                    "adopted_ballot_id": (
                        resolution.adopted_ballot.ballot_id if resolution.adopted_ballot else None
                    ),
                    "conflict_key": resolution.conflict_key,
                    "ordinal": _person_ordinal(resolution.person_id),
                    "detail": {
                        "legal_ballots": [
                            _ballot_dict(ballot) for ballot in resolution.legal_ballots
                        ],
                        "rejected": [
                            {
                                "ballot_id": item.ballot_id,
                                "batch_id": item.batch_id,
                                "reason": item.reason,
                                "raw_value": item.raw_value,
                            }
                            for item in resolution.rejected
                        ],
                        "moved_from_region": resolution.moved_from_region,
                        "explanation_zh": resolution.explanation_zh,
                    },
                }
            )

        report = {
            key: value
            for key, value in computation.items()
            if key != "resolutions"
        }
        report.update(
            {
                "release_id": final_release_id,
                "period_id": period_id,
                "version": version_no,
                "label": label,
                "issued_at": timestamp,
                "input_fingerprint": fingerprint,
                "issued_from_batches": [batch["batch_id"] for batch in batches],
                "api": {
                    "release": f"/-/survey/releases/{final_release_id}",
                    "regions": f"/-/survey/releases/{final_release_id}/regions",
                    "summary_csv": f"/-/survey/releases/{final_release_id}/report.csv",
                },
            }
        )

        self.store.insert_release(
            release_id=final_release_id,
            period_id=period_id,
            version_no=version_no,
            label=label,
            issued_at=timestamp,
            fingerprint=fingerprint,
            summary=report,
            person_rows=person_rows,
            conflicts=computation["conflicts"],
            idempotency_key=idempotency_key,
        )
        return report

    def list_releases(self, period_id: str | None = None) -> list[dict[str, Any]]:
        releases = self.store.list_releases(period_id)
        result = []
        for row in releases:
            summary = json.loads(self.store.get_release_row(row["release_id"])["summary_json"])
            result.append(
                {
                    "release_id": row["release_id"],
                    "period_id": row["period_id"],
                    "version": row["version_no"],
                    "label": row["label"],
                    "issued_at": row["issued_at"],
                    "region_count": row["region_count"],
                    "person_count": row["person_count"],
                    "conflict_count": row["conflict_count"],
                    "headline": self._headline(summary),
                }
            )
        return result

    def latest_release_id(self, period_id: str = DEFAULT_PERIOD) -> str:
        row = self.store.latest_release(period_id)
        if row is None:
            raise SurveyNotFound(f"no release for period {period_id!r}")
        return row["release_id"]

    def resolve_release_id(self, release: str | None, period_id: str = DEFAULT_PERIOD) -> str:
        if not release or release == "latest":
            return self.latest_release_id(period_id)
        row = self.store.resolve_release_identifier(release, period_id)
        if row is None:
            raise SurveyNotFound(f"unknown release {release!r}")
        return row["release_id"]

    def get_release(self, release_id: str) -> dict[str, Any]:
        row = self.store.get_release_row(release_id)
        if row is None:
            raise SurveyNotFound(f"unknown release {release_id!r}")
        return json.loads(row["summary_json"])

    def get_latest_release(self, period_id: str = DEFAULT_PERIOD) -> dict[str, Any]:
        return self.get_release(self.latest_release_id(period_id))

    def region_report(self, release: str, region_id: str, period_id: str = DEFAULT_PERIOD) -> dict[str, Any]:
        release_id = self.resolve_release_id(release, period_id)
        report = self.get_release(release_id)
        region = report["regions"].get(region_id)
        if region is None:
            raise SurveyNotFound(f"region {region_id!r} not present in release {release_id}")
        return {
            "release_id": release_id,
            "version": report["version"],
            "label": report.get("label"),
            "issued_at": report.get("issued_at"),
            "period_id": report.get("period_id"),
            "region": region,
        }

    def all_region_reports(self, release: str, period_id: str = DEFAULT_PERIOD) -> dict[str, Any]:
        release_id = self.resolve_release_id(release, period_id)
        return self.get_release(release_id)

    # ------------------------------------------------------------- pagination

    def observations_page(
        self,
        release: str,
        region_id: str | None = None,
        *,
        page: int = 1,
        page_size: int = 10,
        status: str | None = None,
        period_id: str = DEFAULT_PERIOD,
    ) -> dict[str, Any]:
        release_id = self.resolve_release_id(release, period_id)
        items, total = self.store.page_release_persons(
            release_id,
            region_id=region_id,
            page=page,
            page_size=page_size,
            status=status,
        )
        page = max(1, int(page))
        page_size = max(1, min(int(page_size), 200))
        total_pages = max(1, (total + page_size - 1) // page_size)
        return {
            "ok": True,
            "release_id": release_id,
            "region_id": region_id,
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
            "next_page": page + 1 if page < total_pages else None,
            "previous_page": page - 1 if page > 1 else None,
            "rows": [_public_person_row(item) for item in items],
        }

    # ----------------------------------------------------------------- export

    def export_summary_csv(self, release: str, period_id: str = DEFAULT_PERIOD) -> str:
        release_id = self.resolve_release_id(release, period_id)
        report = self.get_release(release_id)
        fieldnames = [
            "release_id",
            "version",
            "region_id",
            "region_label",
            "frame_count",
            "frame_weight",
            "confirmed_count",
            "covered_weight",
            "missing_count",
            "missing_weight",
            "conflict_count",
            "rejected_ballot_count",
            "headcount_coverage",
            "weight_coverage",
            "quantile_status",
            "p50",
            "p95",
            "p50_interval_low",
            "p50_interval_high",
            "p95_interval_low",
            "p95_interval_high",
        ]
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        for region_id in report["region_order"]:
            region = report["regions"][region_id]
            interval = region["quantile_interval"]
            writer.writerow(
                {
                    "release_id": release_id,
                    "version": report["version"],
                    "region_id": region_id,
                    "region_label": region["region_label"],
                    "frame_count": region["frame_count"],
                    "frame_weight": region["frame_weight"],
                    "confirmed_count": region["confirmed_count"],
                    "covered_weight": region["covered_weight"],
                    "missing_count": region["missing_count"],
                    "missing_weight": region["missing_weight"],
                    "conflict_count": region["conflict_count"],
                    "rejected_ballot_count": region["rejected_ballot_count"],
                    "headcount_coverage": _csv_number(region["headcount_coverage"]),
                    "weight_coverage": _csv_number(region["weight_coverage"]),
                    "quantile_status": region["quantile_status"],
                    "p50": _csv_number(region["p50"]),
                    "p95": _csv_number(region["p95"]),
                    "p50_interval_low": _csv_number(interval["p50"][0]),
                    "p50_interval_high": _csv_number(interval["p50"][1]),
                    "p95_interval_low": _csv_number(interval["p95"][0]),
                    "p95_interval_high": _csv_number(interval["p95"][1]),
                }
            )
        return buffer.getvalue()

    def export_observations_csv(
        self,
        release: str,
        region_id: str | None = None,
        period_id: str = DEFAULT_PERIOD,
    ) -> str:
        release_id = self.resolve_release_id(release, period_id)
        rows = self.store.all_release_persons(release_id, region_id=region_id)
        fieldnames = [
            "release_id",
            "region_id",
            "person_id",
            "frame_region_id",
            "status",
            "value",
            "weight",
            "adopted_ballot_id",
            "conflict_key",
            "legal_ballot_count",
            "rejected_ballot_count",
        ]
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            detail = row.get("detail") or {}
            writer.writerow(
                {
                    "release_id": release_id,
                    "region_id": row["region_id"],
                    "person_id": row["person_id"],
                    "frame_region_id": row["frame_region_id"] or "",
                    "status": row["status"],
                    "value": _csv_number(row["value"]),
                    "weight": _csv_number(row["weight"]),
                    "adopted_ballot_id": row["adopted_ballot_id"] or "",
                    "conflict_key": row["conflict_key"] or "",
                    "legal_ballot_count": len(detail.get("legal_ballots") or []),
                    "rejected_ballot_count": len(detail.get("rejected") or []),
                }
            )
        return buffer.getvalue()

    # ------------------------------------------------------------- internals

    @staticmethod
    def _headline(summary: dict[str, Any]) -> dict[str, Any]:
        return {
            "frame_person_count": summary["totals"]["frame_person_count"],
            "confirmed_person_count": summary["totals"]["confirmed_person_count"],
            "conflict_person_count": summary["totals"]["conflict_person_count"],
            "region_count": summary["totals"]["region_count"],
        }


def _person_ordinal(person_id: str) -> int:
    digits = "".join(char for char in person_id if char.isdigit())
    return int(digits) if digits else 0


def _public_person_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "person_id": row["person_id"],
        "region_id": row["region_id"],
        "frame_region_id": row["frame_region_id"],
        "status": row["status"],
        "value": normalize_number(row["value"]),
        "weight": normalize_number(row["weight"]),
        "adopted_ballot_id": row["adopted_ballot_id"],
        "conflict_key": row["conflict_key"],
        "detail": row.get("detail") or {},
    }


def _ballot_dict(ballot: Ballot) -> dict[str, Any]:
    return {
        "ballot_id": ballot.ballot_id,
        "person_id": ballot.person_id,
        "region_id": ballot.region_id,
        "value": ballot.value,
        "batch_id": ballot.batch_id,
        "batch_seq": ballot.batch_seq,
        "ordinal": ballot.ordinal,
        "is_correction": bool(ballot.is_correction),
        "label": ballot.label,
        "note": ballot.note,
    }


def _csv_number(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def as_frame_row(row: FrameRow | dict[str, Any], batch_id: str) -> FrameRow:
    if isinstance(row, FrameRow):
        return row
    return FrameRow(
        person_id=str(row["person_id"]),
        region_id=str(row["region_id"]),
        weight=float(row.get("weight", 0.0)),
        batch_id=str(row.get("batch_id") or batch_id),
        batch_seq=int(row.get("batch_seq", 0) or 0),
        ordinal=int(row.get("ordinal", 0) or 0),
    )


def as_ballot(row: Ballot | dict[str, Any], batch_id: str) -> Ballot:
    if isinstance(row, Ballot):
        return row
    return Ballot(
        ballot_id=str(row["ballot_id"]),
        person_id=str(row["person_id"]),
        region_id=str(row["region_id"]),
        value=float(row["value"]),
        batch_id=str(row.get("batch_id") or batch_id),
        batch_seq=int(row.get("batch_seq", 0) or 0),
        ordinal=int(row.get("ordinal", 0) or 0),
        is_correction=bool(row.get("is_correction", False)),
        label=row.get("label"),
        note=row.get("note"),
    )
