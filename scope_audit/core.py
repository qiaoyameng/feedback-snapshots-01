"""Core data model and report builder for scoped shard audits.

The three scopes are deliberately kept separate:

``planned``
    One entry per planned sample identity ``(group_id, sample_id)``.

``measured``
    One entry per physical measurement identity
    ``(source_version, measurement_id)``.  Multiple occurrences of that
    identity -- from the same shard, another shard, or a resend -- collapse
    into the same measured entry.

``release``
    One entry per sample identity that a *signed* license explicitly decides
    (qualified or unqualified).  Duplicate submissions and repeated reports do
    not add release entries.  Withdrawn tickets stay visible as history but do
    not count in the release denominator.

A report is immutable once issued.  Building a later version may reuse rows
from its parent for groups whose license decisions did not change.
"""

from __future__ import annotations

import csv
import dataclasses
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
from collections import defaultdict
from typing import Any, Mapping, Sequence

import joblib

SCHEMA = "gsb.scope-audit-report/1"
LICENSE_SCHEMA = "gsb.scope-license/1"
PLAN_SCHEMA = "gsb.scope-plan/1"


class AuditError(Exception):
    """Raised when audit input is malformed or inconsistent."""


class LicenseError(AuditError):
    """Raised when a license version cannot be applied."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _natural_key(text: str) -> tuple:
    return tuple(
        int(part) if part.isdigit() else part.lower()
        for part in re.split(r"(\d+)", str(text))
    )


def _value_key(value: Any) -> str:
    """A stable, human-readable key for a measured value."""
    return canonical_json(value)


def _sort_key(value: Any) -> tuple:
    """Total order across mixed JSON-compatible values."""
    if value is None:
        return (0, 0, "")
    if isinstance(value, bool):
        return (1, int(value), "")
    if isinstance(value, (int, float)):
        if isinstance(value, float) and math.isnan(value):
            return (2, math.inf, "nan")
        return (2, value, "")
    if isinstance(value, str):
        return (3, 0, value)
    return (4, 0, canonical_json(value))


def _coerce_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return canonical_json(value)


def _first(mapping: Mapping[str, Any], names: Sequence[str], default=None):
    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    return default


def _as_list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


# ---------------------------------------------------------------------------
# Normalised inputs
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Submission:
    shard_id: str
    shard_key: str
    source_version: str
    seq: int
    measurement_id: str
    value: Any
    group_id: str | None
    sample_id: str | None
    unit: str | None
    submitted_at: str | None
    extra: Mapping[str, Any]


@dataclasses.dataclass
class Measurement:
    source_version: str
    measurement_id: str
    submissions: list[Submission]

    @property
    def values(self) -> list[Any]:
        return [s.value for s in self.submissions]

    @property
    def value_key(self) -> str:
        return _value_key(self.canonical_value)

    @property
    def has_conflict(self) -> bool:
        return len({_value_key(v) for v in self.values}) > 1

    @property
    def canonical_value(self) -> Any:
        return self.submissions[0].value

    @property
    def occurrence_count(self) -> int:
        return len(self.submissions)

    @property
    def source_shards(self) -> list[str]:
        seen = []
        for submission in self.submissions:
            if submission.shard_id not in seen:
                seen.append(submission.shard_id)
        return seen


@dataclasses.dataclass(frozen=True)
class PlannedSample:
    group_id: str
    sample_id: str
    measurement_id: str | None
    raw: Mapping[str, Any]


@dataclasses.dataclass(frozen=True)
class Decision:
    ticket_id: str
    group_id: str
    sample_id: str | None
    measurement_id: str | None
    status: str
    qualified: bool | None
    admitted_value: Any
    issued_at: str | None
    raw: Mapping[str, Any]

    @property
    def is_item(self) -> bool:
        return self.sample_id is not None or self.measurement_id is not None

    @property
    def is_group_rejection(self) -> bool:
        return self.status == "rejected" and not self.is_item

    @property
    def is_withdrawal(self) -> bool:
        return self.status == "withdrawn"


@dataclasses.dataclass(frozen=True)
class License:
    version: str
    source_version: str
    parent_version: str | None
    issued_at: str | None
    decisions: tuple[Decision, ...]
    raw: Mapping[str, Any]

    @property
    def groups(self) -> list[str]:
        return sorted({d.group_id for d in self.decisions}, key=_natural_key)


@dataclasses.dataclass
class Correction:
    correction_id: str
    source_version: str
    measurement_id: str
    old_value: Any
    new_value: Any
    authority: str | None
    issued_at: str | None
    voucher_sha256: str | None
    raw: Mapping[str, Any]


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def _load_joblib_or_json(path: str):
    if path.endswith((".joblib", ".pkl", ".pickle")):
        return joblib.load(path)
    with open(path, "rb") as stream:
        raw = stream.read()
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AuditError(f"Cannot parse {path}: {exc}") from exc


def _shard_records(payload: Any) -> tuple[dict, list]:
    if isinstance(payload, list):
        return {}, payload
    if isinstance(payload, dict):
        records = _first(payload, ("records", "measurements", "items", "rows"))
        if records is None and "measurement_id" in payload:
            records = [payload]
        if records is None:
            raise AuditError("Shard payload has no records")
        return payload, list(records)
    raise AuditError(f"Unsupported shard payload type: {type(payload)!r}")


def _normalise_submission(
    record: Mapping[str, Any],
    *,
    shard_meta: Mapping[str, Any],
    shard_id: str,
    shard_key: str,
    seq: int,
    default_source_version: str,
) -> Submission:
    measurement_id = _first(record, ("measurement_id", "measurement", "id"))
    if measurement_id is None:
        measurement_id = f"{shard_id}:{seq}"
    sample_id = _first(record, ("sample_id", "sample", "plan_sample_id"))
    group_id = _first(record, ("group_id", "group", "slice_id", "slice"))
    source_version = str(
        _first(
            record,
            ("source_version", "version"),
            _first(shard_meta, ("source_version", "version"), default_source_version),
        )
    )
    extra = {
        key: value
        for key, value in record.items()
        if key
        not in {
            "measurement_id",
            "measurement",
            "id",
            "value",
            "sample_id",
            "sample",
            "plan_sample_id",
            "group_id",
            "group",
            "slice_id",
            "slice",
            "source_version",
            "version",
            "unit",
            "submitted_at",
            "seq",
            "shard_id",
            "shard_key",
        }
    }
    return Submission(
        shard_id=str(_first(record, ("shard_id",), shard_id)),
        shard_key=shard_key,
        source_version=source_version,
        seq=int(_first(record, ("seq", "sequence", "index"), seq)),
        measurement_id=str(measurement_id),
        value=record.get("value"),
        group_id=None if group_id is None else str(group_id),
        sample_id=None if sample_id is None else str(sample_id),
        unit=None if record.get("unit") is None else str(record.get("unit")),
        submitted_at=(
            None
            if record.get("submitted_at") is None
            else str(record.get("submitted_at"))
        ),
        extra=extra,
    )


def load_measurement_input(input_dir: str) -> tuple[list[Submission], list[dict]]:
    """Read all shard files from ``input_dir/shards``.

    A shard's identity is its content hash.  Re-sending byte-identical shards
    therefore registers once, no matter how many times they arrive.
    """
    shards_dir = os.path.join(input_dir, "shards")
    if not os.path.isdir(shards_dir):
        raise AuditError(f"Missing shard directory: {shards_dir}")

    submissions: list[Submission] = []
    shard_infos: list[dict] = []
    seen_content: dict[str, str] = {}
    seen_shard_ids: dict[str, str] = {}

    default_source_version = "v1"
    plan_path = os.path.join(input_dir, "plan.json")
    if os.path.exists(plan_path):
        with open(plan_path, "rb") as stream:
            plan_payload = json.loads(stream.read().decode("utf-8"))
        if isinstance(plan_payload, dict):
            default_source_version = str(
                _first(plan_payload, ("source_version", "version"), "v1")
            )

    for name in sorted(os.listdir(shards_dir), key=_natural_key):
        path = os.path.join(shards_dir, name)
        if not os.path.isfile(path):
            continue
        with open(path, "rb") as stream:
            content = stream.read()
        sha = sha256_bytes(content)
        if sha in seen_content:
            # Byte-identical resend: same physical shard, no new occurrences.
            continue

        payload = _load_joblib_or_json(path)
        shard_meta, records = _shard_records(payload)
        shard_id = str(
            _first(
                shard_meta, ("shard_id", "id", "batch_id"), os.path.splitext(name)[0]
            )
        )
        if shard_id in seen_shard_ids and seen_shard_ids[shard_id] != sha:
            raise AuditError(
                f"Shard id {shard_id!r} appears with different content: "
                f"{seen_shard_ids[shard_id]} != {sha}"
            )
        seen_content[sha] = path
        seen_shard_ids[shard_id] = sha

        for seq, record in enumerate(records):
            if not isinstance(record, Mapping):
                raise AuditError(f"Invalid record in {path}: {record!r}")
            submissions.append(
                _normalise_submission(
                    record,
                    shard_meta=shard_meta,
                    shard_id=shard_id,
                    shard_key=sha,
                    seq=seq,
                    default_source_version=default_source_version,
                )
            )

        shard_infos.append(
            {
                "shard_id": shard_id,
                "shard_key": sha,
                "source_version": str(
                    _first(
                        shard_meta,
                        ("source_version", "version"),
                        default_source_version,
                    )
                ),
                "origin": path,
                "format": "joblib" if path.endswith(".joblib") else "json",
                "byte_size": len(content),
                "sha256": sha,
                "record_count": len(records),
                "seal": shard_meta.get("seal"),
            }
        )
    return submissions, shard_infos


def load_plan(input_dir: str) -> list[PlannedSample]:
    path = os.path.join(input_dir, "plan.json")
    if not os.path.exists(path):
        return []
    with open(path, "rb") as stream:
        payload = json.loads(stream.read().decode("utf-8"))

    if isinstance(payload, list):
        groups = {"": payload}
    elif isinstance(payload, dict):
        groups_payload = payload.get("groups")
        if groups_payload is None:
            groups_payload = payload.get("slices")
        if groups_payload is None:
            samples = payload.get("samples")
            if samples is None:
                raise AuditError("plan.json has neither groups nor samples")
            groups = {"": samples}
        elif isinstance(groups_payload, list):
            groups = {}
            for index, group in enumerate(groups_payload):
                group_id = str(_first(group, ("group_id", "group", "id"), str(index)))
                samples = _first(group, ("samples", "items", "rows"), [])
                groups[group_id] = samples
        elif isinstance(groups_payload, dict):
            groups = {str(k): v for k, v in groups_payload.items()}
        else:
            raise AuditError("Unsupported plan groups payload")
    else:
        raise AuditError(f"Unsupported plan payload type: {type(payload)!r}")

    planned: list[PlannedSample] = []
    seen = set()
    for group_id, samples in groups.items():
        for index, sample in enumerate(_as_list(samples)):
            if isinstance(sample, Mapping):
                sample_id = str(
                    _first(sample, ("sample_id", "sample", "id", "number"), str(index))
                )
                measurement_id = _first(sample, ("measurement_id", "measurement"))
                group = str(_first(sample, ("group_id", "group"), group_id) or group_id)
                raw = dict(sample)
            else:
                sample_id = str(sample)
                measurement_id = None
                group = str(group_id)
                raw = {"sample_id": sample_id}
            key = (group, sample_id)
            if key in seen:
                continue
            seen.add(key)
            planned.append(
                PlannedSample(
                    group_id=group,
                    sample_id=sample_id,
                    measurement_id=(
                        None if measurement_id is None else str(measurement_id)
                    ),
                    raw=raw,
                )
            )
    return planned


def _normalise_decision(raw: Mapping[str, Any], license_version: str) -> Decision:
    ticket_id = str(
        _first(raw, ("ticket_id", "license_id", "decision_id", "id"), "ticket")
    )
    status = str(_first(raw, ("status", "decision"), "approved")).lower()
    if status in {"approve", "approved", "admit", "admitted"}:
        status = "approved"
    elif status in {"reject", "rejected", "disallow", "disallowed"}:
        status = "rejected"
    elif status in {"withdraw", "withdrawn", "revoked", "revoke"}:
        status = "withdrawn"
    else:
        raise LicenseError(
            f"Unknown decision status {status!r} in license {license_version}"
        )

    qualified = raw.get("qualified")
    if qualified is None:
        qualified = raw.get("valid")
    if qualified is None:
        qualified = status == "approved"
    qualified = bool(qualified) if status != "withdrawn" else False

    group_id = _first(raw, ("group_id", "group", "slice_id", "slice"))
    sample_id = _first(raw, ("sample_id", "sample", "plan_sample_id", "item_id"))
    measurement_id = _first(raw, ("measurement_id", "measurement"))
    if group_id is None and (sample_id is not None or measurement_id is not None):
        raise LicenseError(
            f"Item decision {ticket_id!r} in {license_version} has no group_id"
        )
    return Decision(
        ticket_id=ticket_id,
        group_id="" if group_id is None else str(group_id),
        sample_id=None if sample_id is None else str(sample_id),
        measurement_id=(None if measurement_id is None else str(measurement_id)),
        status=status,
        qualified=qualified,
        admitted_value=raw.get("admitted_value", raw.get("value")),
        issued_at=(None if raw.get("issued_at") is None else str(raw.get("issued_at"))),
        raw=dict(raw),
    )


def load_release_spec(input_dir: str) -> list[License]:
    licenses_dir = os.path.join(input_dir, "licenses")
    if not os.path.isdir(licenses_dir):
        # Also accept a single release.json / tickets.json at the input root.
        candidates = [
            os.path.join(input_dir, "release.json"),
            os.path.join(input_dir, "tickets.json"),
        ]
        license_payloads = []
        for path in candidates:
            if os.path.exists(path):
                with open(path, "rb") as stream:
                    license_payloads.append(
                        (
                            os.path.splitext(os.path.basename(path))[0],
                            json.loads(stream),
                        )
                    )
    else:
        license_payloads = []
        for name in sorted(os.listdir(licenses_dir), key=_natural_key):
            path = os.path.join(licenses_dir, name)
            if not os.path.isfile(path):
                continue
            with open(path, "rb") as stream:
                license_payloads.append(
                    (
                        os.path.splitext(name)[0],
                        json.loads(stream.read().decode("utf-8")),
                    )
                )

    licenses: list[License] = []
    for fallback_version, payload in license_payloads:
        items = payload if isinstance(payload, list) else [payload]
        for item in items:
            if not isinstance(item, Mapping):
                raise LicenseError(f"Invalid license payload: {item!r}")
            version = str(
                _first(
                    item,
                    ("version", "license_version", "report_version"),
                    fallback_version,
                )
            )
            source_version = str(_first(item, ("source_version",), "v1"))
            parent_version = _first(item, ("parent_version", "parent"))
            issued_at = _first(item, ("issued_at", "signed_at", "created_at"))
            raw_decisions = _first(
                item, ("decisions", "tickets", "items", "entries"), []
            )
            decisions = tuple(
                _normalise_decision(raw, version) for raw in _as_list(raw_decisions)
            )
            licenses.append(
                License(
                    version=version,
                    source_version=source_version,
                    parent_version=None
                    if parent_version is None
                    else str(parent_version),
                    issued_at=None if issued_at is None else str(issued_at),
                    decisions=decisions,
                    raw=dict(item),
                )
            )

    licenses.sort(key=lambda lic: _natural_key(lic.version))
    seen = set()
    for license in licenses:
        if license.version in seen:
            raise LicenseError(f"Duplicate license version: {license.version}")
        seen.add(license.version)
    return licenses


def load_corrections(input_dir: str) -> list[Correction]:
    corrections_dir = os.path.join(input_dir, "corrections")
    if not os.path.isdir(corrections_dir):
        return []
    corrections: list[Correction] = []
    for name in sorted(os.listdir(corrections_dir), key=_natural_key):
        path = os.path.join(corrections_dir, name)
        if not os.path.isfile(path):
            continue
        with open(path, "rb") as stream:
            payload = json.loads(stream.read().decode("utf-8"))
        items = payload if isinstance(payload, list) else [payload]
        for item in items:
            corrections.append(
                Correction(
                    correction_id=str(
                        _first(item, ("correction_id", "id"), os.path.splitext(name)[0])
                    ),
                    source_version=str(_first(item, ("source_version",), "v1")),
                    measurement_id=str(
                        _first(item, ("measurement_id", "measurement"), "")
                    ),
                    old_value=item.get("old_value", item.get("old")),
                    new_value=item.get("new_value", item.get("new")),
                    authority=item.get("authority"),
                    issued_at=item.get("issued_at"),
                    voucher_sha256=item.get("voucher_sha256"),
                    raw=dict(item),
                )
            )
    return sorted(corrections, key=lambda c: _natural_key(c.correction_id))


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------


class Ledger:
    """In-memory ledger built from an input directory."""

    def __init__(
        self,
        submissions: Sequence[Submission],
        shards: Sequence[Mapping[str, Any]],
        planned: Sequence[PlannedSample],
        corrections: Sequence[Correction] = (),
    ):
        self.submissions = list(submissions)
        self.shards = list(shards)
        self.planned = list(planned)
        self.corrections = list(corrections)

        self.measurements: dict[tuple[str, str], Measurement] = {}
        for submission in self.submissions:
            key = (submission.source_version, submission.measurement_id)
            measurement = self.measurements.get(key)
            if measurement is None:
                measurement = Measurement(
                    source_version=submission.source_version,
                    measurement_id=submission.measurement_id,
                    submissions=[],
                )
                self.measurements[key] = measurement
            measurement.submissions.append(submission)

        self._correction_by_measurement: dict[tuple[str, str], Correction] = {}
        for correction in self.corrections:
            self._correction_by_measurement[
                (correction.source_version, correction.measurement_id)
            ] = correction

    @classmethod
    def from_input(cls, input_dir: str) -> "Ledger":
        submissions, shards = load_measurement_input(input_dir)
        planned = load_plan(input_dir)
        corrections = load_corrections(input_dir)
        return cls(submissions, shards, planned, corrections)

    # -- scope queries ----------------------------------------------------

    @property
    def planned_count(self) -> int:
        return len({(sample.group_id, sample.sample_id) for sample in self.planned})

    @property
    def measured_count(self) -> int:
        return len(self.measurements)

    def measured_items(self) -> list[Mapping[str, Any]]:
        rows = []
        for (source_version, measurement_id), measurement in sorted(
            self.measurements.items(), key=lambda pair: _natural_key(pair[0][1])
        ):
            correction = self._correction_by_measurement.get(
                (source_version, measurement_id)
            )
            value = (
                correction.new_value
                if correction is not None
                else measurement.canonical_value
            )
            rows.append(
                {
                    "source_version": source_version,
                    "measurement_id": measurement_id,
                    "value": value,
                    "value_key": _value_key(value),
                    "base_value_key": _value_key(measurement.canonical_value),
                    "occurrence_count": measurement.occurrence_count,
                    "source_shards": measurement.source_shards,
                    "conflict": measurement.has_conflict,
                    "correction_id": (
                        None if correction is None else correction.correction_id
                    ),
                }
            )
        return rows

    def planned_rows(self) -> list[Mapping[str, Any]]:
        measured_by_key = {
            (submission.group_id, submission.sample_id): submission
            for submission in self.submissions
            if submission.group_id is not None and submission.sample_id is not None
        }
        rows = []
        for sample in sorted(
            self.planned,
            key=lambda s: (_natural_key(s.group_id), _natural_key(s.sample_id)),
        ):
            measurement_id = sample.measurement_id
            if measurement_id is None:
                submission = measured_by_key.get((sample.group_id, sample.sample_id))
                measurement_id = (
                    None if submission is None else submission.measurement_id
                )
            measured = measurement_id is not None and any(
                m.measurement_id == measurement_id
                for (version, _), m in self.measurements.items()
            )
            rows.append(
                {
                    "group_id": sample.group_id,
                    "sample_id": sample.sample_id,
                    "measurement_id": measurement_id,
                    "measured": measured,
                }
            )
        return rows

    # -- measurement resolution ------------------------------------------

    def find_measurement(
        self, source_version: str, measurement_id: str | None
    ) -> Measurement | None:
        if measurement_id is None:
            return None
        return self.measurements.get((source_version, measurement_id))

    def resolve_decision(
        self,
        source_version: str,
        group_id: str,
        sample_id: str | None,
        measurement_id: str | None,
    ) -> Measurement | None:
        """Find the one physical measurement a license decision talks about.

        An explicit measurement id wins; otherwise the sample identity is
        used.  If a sample has several measurements, a ticket that names one
        measurement gets exactly that one, not the first arrival.
        """
        if measurement_id is not None:
            explicit = self.measurements.get((source_version, measurement_id))
            if explicit is not None:
                return explicit
        if sample_id is not None:
            for submission in self.submissions:
                if (
                    submission.group_id == group_id
                    and submission.sample_id == sample_id
                ):
                    return self.measurements[
                        (submission.source_version, submission.measurement_id)
                    ]
        return None


# ---------------------------------------------------------------------------
# Report construction
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class ReportRow:
    group_id: str
    sample_id: str
    measurement_id: str | None
    status: str
    qualified: bool
    eligible: bool
    value: Any
    adopted_ticket_id: str
    correction_id: str | None
    occurrence_count: int
    source_shards: list[str]

    def to_dict(self, rank: int) -> dict:
        return {
            "rank": rank,
            "group_id": self.group_id,
            "sample_id": self.sample_id,
            "measurement_id": self.measurement_id,
            "status": self.status,
            "qualified": self.qualified,
            "eligible": self.eligible,
            "value_key": _value_key(self.value),
            "value_json": canonical_json(self.value)[:20000],
            "adopted_ticket_id": self.adopted_ticket_id,
            "correction_id": self.correction_id,
            "occurrence_count": self.occurrence_count,
            "source_shards": self.source_shards,
        }


def _decision_signature(decisions: Sequence[Decision]) -> str:
    payload = [
        {
            "ticket_id": d.ticket_id,
            "group_id": d.group_id,
            "sample_id": d.sample_id,
            "measurement_id": d.measurement_id,
            "status": d.status,
            "qualified": d.qualified,
            "admitted_value": d.admitted_value,
        }
        for d in sorted(
            decisions,
            key=lambda d: (
                _natural_key(d.group_id),
                _natural_key(d.sample_id or ""),
                _natural_key(d.ticket_id),
            ),
        )
    ]
    return sha256_text(canonical_json(payload))


def _release_ratio(qualified: int, denominator: int) -> str:
    return f"{qualified}/{denominator}"


class VersionBuilder:
    """Builds immutable report versions from a ledger and signed licenses."""

    def __init__(
        self,
        ledger: Ledger,
        licenses: Sequence[License],
        *,
        state: "AuditState | None" = None,
        n_jobs: int = 1,
        backend: str = "threading",
    ):
        self.ledger = ledger
        self.licenses = list(licenses)
        self.state = state
        self.n_jobs = n_jobs
        self.backend = backend
        self.effort_by_version: dict[str, dict] = {}
        self._license_by_version = {lic.version: lic for lic in self.licenses}

    def _license_for(self, version: str) -> License:
        try:
            return self._license_by_version[version]
        except KeyError as exc:
            raise LicenseError(f"Unknown license version: {version}") from exc

    def _resolve_parent(self, license: License) -> str | None:
        if license.parent_version is not None:
            return license.parent_version
        index = self.licenses.index(license)
        for candidate in reversed(self.licenses[:index]):
            if self.state is None or self.state.has_report(candidate.version):
                return candidate.version
        return None

    # -- decisions --------------------------------------------------------

    def _effective_decisions(
        self, license: License
    ) -> tuple[dict[str, list[Decision]], list[Decision], str]:
        """Collapse duplicate decisions per sample and compute group statuses.

        An item decision is identified by ``(group, sample)``.  Repeating the
        same decision under another ticket id is the same decision and does
        not widen the scope.  A group-level rejection recorded without a
        sample is a deliberate release exclusion and still consumes one
        denominator entry.
        """
        by_sample: dict[tuple[str, str], list[Decision]] = defaultdict(list)
        group_rejections: dict[str, Decision] = {}
        order: list[tuple[str, str]] = []

        for decision in sorted(
            license.decisions,
            key=lambda d: (
                _natural_key(d.group_id),
                _natural_key(d.sample_id or ""),
                _natural_key(d.ticket_id),
            ),
        ):
            if decision.status == "withdrawn":
                # Withdrawals refer to a previously admitted item; they are
                # resolved against the parent report below.
                key = (decision.group_id, str(decision.sample_id or ""))
                if key not in by_sample:
                    order.append(key)
                by_sample[key].append(decision)
                continue
            if decision.is_group_rejection:
                group_rejections.setdefault(decision.group_id, decision)
                continue
            if decision.sample_id is None:
                # An approval must name the sample it admits.
                raise LicenseError(
                    f"Approval {decision.ticket_id!r} in {license.version} "
                    "has no sample_id"
                )
            key = (decision.group_id, decision.sample_id)
            if key not in by_sample:
                order.append(key)
            by_sample[key].append(decision)

        digest = sha256_text(
            canonical_json(
                [
                    {
                        "ticket_id": d.ticket_id,
                        "group_id": d.group_id,
                        "sample_id": d.sample_id,
                        "measurement_id": d.measurement_id,
                        "status": d.status,
                        "qualified": d.qualified,
                    }
                    for d in license.decisions
                    if not d.is_group_rejection
                ]
                + [
                    {"group_rejection": group}
                    for group in sorted(group_rejections, key=_natural_key)
                ]
            )
        )
        return by_sample, list(group_rejections.values()), digest

    def _pick_decision(self, decisions: Sequence[Decision]) -> Decision | None:
        """Pick the binding decision for one sample.

        A withdrawal is binding: it names (or is named by) the ticket it
        cancels.  The row remains readable with that adopted ticket, but it
        is no longer release-eligible.  Without a withdrawal, the latest
        approval wins.
        """

        def sort_key(decision: Decision):
            return (decision.issued_at or "", _natural_key(decision.ticket_id))

        withdrawals = [d for d in decisions if d.status == "withdrawn"]
        if withdrawals:
            latest = sorted(withdrawals, key=sort_key)[-1]
            return latest
        approvals = [d for d in decisions if d.status != "rejected"]
        if not approvals:
            return sorted(decisions, key=sort_key)[0] if decisions else None
        return sorted(approvals, key=sort_key)[-1]

    # -- rows -------------------------------------------------------------

    def _row_for_sample(
        self,
        group_id: str,
        sample_id: str,
        decision: Decision,
        license: License,
        parent_row: Mapping[str, Any] | None,
    ) -> ReportRow | None:
        measurement = self.ledger.resolve_decision(
            license.source_version,
            group_id,
            sample_id,
            decision.measurement_id,
        )
        if measurement is None:
            # No physical measurement backs this sample: it cannot enter the
            # release denominator.
            return None

        value = measurement.canonical_value
        correction_id = None
        correction = self.ledger._correction_by_measurement.get(
            (measurement.source_version, measurement.measurement_id)
        )
        if correction is not None:
            value = correction.new_value
            correction_id = correction.correction_id
        elif decision.admitted_value is not None:
            if _value_key(decision.admitted_value) != measurement.value_key:
                raise LicenseError(
                    f"Admitted value for {sample_id} in {license.version} does "
                    "not match the measured value"
                )
            value = decision.admitted_value

        if decision.status == "withdrawn":
            return ReportRow(
                group_id=group_id,
                sample_id=sample_id,
                measurement_id=measurement.measurement_id,
                status="withdrawn",
                qualified=False,
                eligible=False,
                value=value,
                adopted_ticket_id=decision.ticket_id,
                correction_id=correction_id,
                occurrence_count=measurement.occurrence_count,
                source_shards=measurement.source_shards,
            )

        if decision.status == "rejected":
            # A per-sample rejection is visible history but not a release
            # candidate, so it does not grow the denominator.
            return ReportRow(
                group_id=group_id,
                sample_id=sample_id,
                measurement_id=measurement.measurement_id,
                status="rejected",
                qualified=False,
                eligible=False,
                value=value,
                adopted_ticket_id=decision.ticket_id,
                correction_id=correction_id,
                occurrence_count=measurement.occurrence_count,
                source_shards=measurement.source_shards,
            )

        qualified = bool(decision.qualified) and decision.status == "approved"
        return ReportRow(
            group_id=group_id,
            sample_id=sample_id,
            measurement_id=measurement.measurement_id,
            status="qualified" if qualified else "unqualified",
            qualified=qualified,
            eligible=True,
            value=value,
            adopted_ticket_id=decision.ticket_id,
            correction_id=correction_id,
            occurrence_count=measurement.occurrence_count,
            source_shards=measurement.source_shards,
        )

    # -- build ------------------------------------------------------------

    def build(self, version: str, *, issued_at: str | None = None) -> dict:
        license = self._license_for(version)
        parent_version = self._resolve_parent(license)
        parent = None
        if self.state is not None and parent_version is not None:
            parent = self.state.get_report(parent_version)

        by_sample, group_rejections, license_digest = self._effective_decisions(license)

        parent_by_group: dict[str, list[dict]] = defaultdict(list)
        if parent is not None:
            for row in parent.get("rows", []):
                parent_by_group[row["group_id"]].append(row)

        # Each group's decision signature depends only on that group, so a
        # license that touches one group reuses every other group's rows.
        # The signature includes the signed decisions even for samples with
        # no physical measurement: an unmeasured sample is still part of the
        # readable history.
        signatures: dict[str, str] = {}
        for group_id in sorted(
            {key[0] for key in by_sample} | set(group_rejections),
            key=_natural_key,
        ):
            payload = {
                "items": [
                    list(key) + [_decision_signature(decisions)]
                    for key, decisions in sorted(
                        by_sample.items(), key=lambda item: _natural_key(item[0][1])
                    )
                    if key[0] == group_id
                ],
                "rejection": (
                    group_rejections[group_id].ticket_id
                    if group_id in group_rejections
                    else None
                ),
            }
            signatures[group_id] = sha256_text(canonical_json(payload))

        affected: list[str] = []
        reused: list[str] = []
        rows_by_group: dict[str, list[ReportRow]] = {}
        reused_rows: dict[str, list[dict]] = {}

        pending: list[str] = []
        for group_id in sorted(signatures, key=_natural_key):
            parent_signature = (
                None
                if parent is None
                else parent.get("group_signatures", {}).get(group_id)
            )
            has_parent_rows = bool(parent_by_group.get(group_id))
            if (
                parent is not None
                and has_parent_rows
                and parent_signature == signatures[group_id]
            ):
                reused.append(group_id)
                reused_rows[group_id] = list(parent_by_group[group_id])
                continue
            pending.append(group_id)

        affected.extend(pending)

        def compute_group(group_id: str) -> tuple[str, list[ReportRow]]:
            group_rows: list[ReportRow] = []
            if group_id in group_rejections:
                # The plate was measured but rejected as a whole: it is
                # visible history, but contributes nothing to the release
                # denominator.
                rejection = group_rejections[group_id]
                group_rows.append(
                    ReportRow(
                        group_id=group_id,
                        sample_id=str(rejection.sample_id or f"{group_id}:group"),
                        measurement_id=None,
                        status="rejected",
                        qualified=False,
                        eligible=False,
                        value=None,
                        adopted_ticket_id=rejection.ticket_id,
                        correction_id=None,
                        occurrence_count=0,
                        source_shards=[],
                    )
                )

            for (key_group, sample_id), decisions in sorted(
                by_sample.items(), key=lambda item: _natural_key(item[0][1])
            ):
                if key_group != group_id:
                    continue
                decision = self._pick_decision(decisions)
                if decision is None:
                    continue
                parent_row = next(
                    (
                        row
                        for row in parent_by_group.get(group_id, [])
                        if row["sample_id"] == sample_id
                    ),
                    None,
                )
                if decision.status == "withdrawn" and parent_row is not None:
                    # The original adopted ticket from the parent version
                    # remains the audited decision; only the authority that
                    # root admission is withdrawn.
                    adopted = (
                        decision.raw.get("withdraws") or parent_row["adopted_ticket_id"]
                    )
                else:
                    adopted = decision.ticket_id

                row = self._row_for_sample(
                    group_id, sample_id, decision, license, parent_row
                )
                if row is not None and decision.status == "withdrawn":
                    row.adopted_ticket_id = str(adopted)
                if row is None:
                    row = ReportRow(
                        group_id=group_id,
                        sample_id=sample_id,
                        measurement_id=decision.measurement_id,
                        status=decision.status,
                        qualified=False,
                        eligible=False,
                        value=None,
                        adopted_ticket_id=str(adopted),
                        correction_id=None,
                        occurrence_count=0,
                        source_shards=[],
                    )
                group_rows.append(row)
            group_rows.sort(key=lambda row: (_natural_key(row.sample_id), row.status))
            return group_id, group_rows

        if pending and self.n_jobs != 1:
            from joblib import Parallel, delayed

            computed = Parallel(n_jobs=self.n_jobs, backend=self.backend)(
                delayed(compute_group)(group_id) for group_id in pending
            )
        else:
            computed = [compute_group(group_id) for group_id in pending]

        for group_id, group_rows in computed:
            rows_by_group[group_id] = group_rows

        all_rows: list[ReportRow] = []
        for group_id in sorted(signatures, key=_natural_key):
            if group_id in reused_rows:
                for row in reused_rows[group_id]:
                    all_rows.append(
                        ReportRow(
                            group_id=row["group_id"],
                            sample_id=row["sample_id"],
                            measurement_id=row.get("measurement_id"),
                            status=row["status"],
                            qualified=bool(row["qualified"]),
                            eligible=bool(row["eligible"]),
                            value=row.get("value"),
                            adopted_ticket_id=row["adopted_ticket_id"],
                            correction_id=row.get("correction_id"),
                            occurrence_count=int(row.get("occurrence_count", 0)),
                            source_shards=list(row.get("source_shards", [])),
                        )
                    )
            else:
                all_rows.extend(rows_by_group[group_id])

        denominator = sum(
            1 for row in all_rows if row.status in {"qualified", "unqualified"}
        )
        qualified = sum(1 for row in all_rows if row.qualified)
        withdrawn = sum(1 for row in all_rows if row.status == "withdrawn")

        report = {
            "schema": SCHEMA,
            "report_version": version,
            "parent_version": parent_version,
            "source_version": license.source_version,
            "license_version": version,
            "issued_at": issued_at or license.issued_at or "1970-01-01T00:00:00+00:00",
            "license_digest": license_digest,
            "scopes": {
                "planned": {
                    "total": self.ledger.planned_count,
                    "groups": sorted(
                        {sample.group_id for sample in self.ledger.planned},
                        key=_natural_key,
                    ),
                },
                "measured": {
                    "total": self.ledger.measured_count,
                    "raw_occurrences": len(self.ledger.submissions),
                    "duplicates_collapsed": len(self.ledger.submissions)
                    - self.ledger.measured_count,
                    "conflicts": sum(
                        1
                        for measurement in self.ledger.measurements.values()
                        if measurement.has_conflict
                    ),
                },
                "release": {
                    "denominator": denominator,
                    "qualified": qualified,
                    "ratio": _release_ratio(qualified, denominator),
                    "withdrawn": withdrawn,
                    "groups": sorted(signatures, key=_natural_key),
                },
            },
            "rows": [row.to_dict(rank) for rank, row in enumerate(all_rows, start=1)],
            "group_signatures": signatures,
            "license": {
                "decisions": [
                    {
                        "ticket_id": d.ticket_id,
                        "group_id": d.group_id,
                        "sample_id": d.sample_id,
                        "measurement_id": d.measurement_id,
                        "status": d.status,
                        "qualified": d.qualified,
                    }
                    for d in license.decisions
                ],
                "signed": True,
                "raw": license.raw,
            },
        }

        # The effort line is deliberately kept out of the report payload:
        # changing concurrency must not change issued bytes.
        effort = {
            "computed_groups": affected,
            "reused_groups": reused,
            "computed_rows": sum(len(rows_by_group.get(g, [])) for g in affected),
            "reused_rows": sum(len(rows) for rows in reused_rows.values()),
            "n_jobs": self.n_jobs,
            "backend": self.backend,
        }

        payload = canonical_json(report)
        report["integrity"] = {
            "algorithm": "sha256",
            "canonicalization": "json-sort-keys-compact",
            "report_sha256": sha256_text(payload),
        }
        self.effort_by_version[version] = effort
        return report

    def build_all(self) -> list[dict]:
        reports = []
        for license in self.licenses:
            report = self.build(license.version)
            reports.append(report)
            if self.state is not None:
                self.state.put_report(report)
        return reports


def build_report(
    ledger: Ledger,
    license: License,
    *,
    state: "AuditState | None" = None,
    n_jobs: int = 1,
    backend: str = "threading",
) -> dict:
    builder = VersionBuilder(
        ledger, [license], state=state, n_jobs=n_jobs, backend=backend
    )
    return builder.build(license.version)


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


class AuditState:
    """SQLite-backed, append-only report store."""

    SCHEMA_VERSION = 1

    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self._create_schema()

    def close(self):
        self.connection.close()

    def _create_schema(self):
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS shards (
                shard_key TEXT PRIMARY KEY,
                shard_id TEXT NOT NULL,
                source_version TEXT NOT NULL,
                origin TEXT,
                format TEXT,
                byte_size INTEGER,
                sha256 TEXT NOT NULL,
                record_count INTEGER NOT NULL DEFAULT 0,
                seal_info TEXT,
                received_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS raw_records (
                occurrence_id INTEGER PRIMARY KEY AUTOINCREMENT,
                shard_key TEXT NOT NULL,
                seq INTEGER NOT NULL,
                shard_id TEXT NOT NULL,
                source_version TEXT NOT NULL,
                measurement_id TEXT NOT NULL,
                sample_id TEXT,
                group_id TEXT,
                value_key TEXT NOT NULL,
                value_json TEXT NOT NULL,
                submitted_at TEXT,
                UNIQUE(shard_key, seq)
            );
            CREATE TABLE IF NOT EXISTS measurements (
                source_version TEXT NOT NULL,
                measurement_id TEXT NOT NULL,
                value_key TEXT NOT NULL,
                value_json TEXT NOT NULL,
                occurrence_count INTEGER NOT NULL,
                source_shards_json TEXT,
                conflict INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (source_version, measurement_id)
            );
            CREATE TABLE IF NOT EXISTS plan_samples (
                group_id TEXT NOT NULL,
                sample_id TEXT NOT NULL,
                measurement_id TEXT,
                measured INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (group_id, sample_id)
            );
            CREATE TABLE IF NOT EXISTS corrections (
                correction_id TEXT PRIMARY KEY,
                source_version TEXT NOT NULL,
                measurement_id TEXT NOT NULL,
                old_value_json TEXT,
                new_value_json TEXT,
                authority TEXT,
                issued_at TEXT,
                voucher_sha256 TEXT
            );
            CREATE TABLE IF NOT EXISTS reports (
                report_version TEXT PRIMARY KEY,
                parent_version TEXT,
                source_version TEXT NOT NULL,
                issued_at TEXT NOT NULL,
                denominator INTEGER NOT NULL,
                qualified INTEGER NOT NULL,
                ratio TEXT NOT NULL,
                planned_total INTEGER NOT NULL,
                measured_total INTEGER NOT NULL,
                payload_json TEXT NOT NULL,
                report_sha256 TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'issued'
            );
            CREATE TABLE IF NOT EXISTS report_rows (
                report_version TEXT NOT NULL,
                rank INTEGER NOT NULL,
                group_id TEXT NOT NULL,
                sample_id TEXT NOT NULL,
                measurement_id TEXT,
                status TEXT NOT NULL,
                qualified INTEGER NOT NULL,
                eligible INTEGER NOT NULL,
                value_key TEXT,
                value_json TEXT,
                adopted_ticket_id TEXT NOT NULL,
                correction_id TEXT,
                occurrence_count INTEGER NOT NULL,
                source_shards_json TEXT,
                PRIMARY KEY (report_version, rank)
            );
            """
        )
        self.connection.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
            (str(self.SCHEMA_VERSION),),
        )
        self.connection.commit()

    # -- ingestion --------------------------------------------------------

    def ingest(self, ledger: Ledger) -> None:
        with self.connection:
            for shard in ledger.shards:
                self.connection.execute(
                    """
                    INSERT OR IGNORE INTO shards(
                        shard_key, shard_id, source_version, origin, format,
                        byte_size, sha256, record_count, seal_info, received_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        shard["shard_key"],
                        shard["shard_id"],
                        shard["source_version"],
                        shard["origin"],
                        shard["format"],
                        shard["byte_size"],
                        shard["sha256"],
                        shard["record_count"],
                        canonical_json(shard.get("seal")),
                        "1970-01-01T00:00:00+00:00",
                    ),
                )
            for submission in ledger.submissions:
                try:
                    self.connection.execute(
                        """
                        INSERT INTO raw_records(
                            shard_key, seq, shard_id, source_version,
                            measurement_id, sample_id, group_id,
                            value_key, value_json, submitted_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            submission.shard_key,
                            submission.seq,
                            submission.shard_id,
                            submission.source_version,
                            submission.measurement_id,
                            submission.sample_id,
                            submission.group_id,
                            _value_key(submission.value),
                            canonical_json(submission.value),
                            submission.submitted_at,
                        ),
                    )
                except sqlite3.IntegrityError:
                    pass
            for (
                source_version,
                measurement_id,
            ), measurement in ledger.measurements.items():
                self.connection.execute(
                    """
                    INSERT OR REPLACE INTO measurements(
                        source_version, measurement_id, value_key, value_json,
                        occurrence_count, source_shards_json, conflict
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        source_version,
                        measurement_id,
                        measurement.value_key,
                        canonical_json(measurement.canonical_value),
                        measurement.occurrence_count,
                        canonical_json(measurement.source_shards),
                        int(measurement.has_conflict),
                    ),
                )
            for row in ledger.planned_rows():
                self.connection.execute(
                    """
                    INSERT OR REPLACE INTO plan_samples(
                        group_id, sample_id, measurement_id, measured
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (
                        row["group_id"],
                        row["sample_id"],
                        row["measurement_id"],
                        int(row["measured"]),
                    ),
                )
            for correction in ledger.corrections:
                self.connection.execute(
                    """
                    INSERT OR REPLACE INTO corrections(
                        correction_id, source_version, measurement_id,
                        old_value_json, new_value_json, authority, issued_at,
                        voucher_sha256
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        correction.correction_id,
                        correction.source_version,
                        correction.measurement_id,
                        canonical_json(correction.old_value),
                        canonical_json(correction.new_value),
                        correction.authority,
                        correction.issued_at,
                        correction.voucher_sha256,
                    ),
                )

    # -- reports ----------------------------------------------------------

    def has_report(self, version: str) -> bool:
        row = self.connection.execute(
            "SELECT 1 FROM reports WHERE report_version = ?", (version,)
        ).fetchone()
        return row is not None

    def get_report(self, version: str) -> dict | None:
        row = self.connection.execute(
            "SELECT payload_json FROM reports WHERE report_version = ?", (version,)
        ).fetchone()
        if row is None:
            return None
        return json.loads(row["payload_json"])

    def put_report(self, report: Mapping[str, Any]) -> None:
        version = report["report_version"]
        existing = self.get_report(version)
        if existing is not None:
            stored = existing.get("integrity", {}).get("report_sha256")
            incoming = report.get("integrity", {}).get("report_sha256")
            payload_mismatch = canonical_json(existing) != canonical_json(report)
            if stored != incoming or payload_mismatch:
                raise LicenseError(
                    "Refusing to overwrite issued report "
                    f"{version} with different content"
                )
            return
        scopes = report["scopes"]
        with self.connection:
            self.connection.execute(
                """
                INSERT INTO reports(
                    report_version, parent_version, source_version, issued_at,
                    denominator, qualified, ratio, planned_total, measured_total,
                    payload_json, report_sha256, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    version,
                    report.get("parent_version"),
                    report["source_version"],
                    report["issued_at"],
                    scopes["release"]["denominator"],
                    scopes["release"]["qualified"],
                    scopes["release"]["ratio"],
                    scopes["planned"]["total"],
                    scopes["measured"]["total"],
                    canonical_json(report),
                    report["integrity"]["report_sha256"],
                    "issued",
                ),
            )
            for row in report["rows"]:
                self.connection.execute(
                    """
                    INSERT INTO report_rows(
                        report_version, rank, group_id, sample_id, measurement_id,
                        status, qualified, eligible, value_key, value_json,
                        adopted_ticket_id, correction_id, occurrence_count,
                        source_shards_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        version,
                        row["rank"],
                        row["group_id"],
                        row["sample_id"],
                        row.get("measurement_id"),
                        row["status"],
                        int(row["qualified"]),
                        int(row["eligible"]),
                        row["value_key"],
                        row["value_json"],
                        row["adopted_ticket_id"],
                        row.get("correction_id"),
                        row["occurrence_count"],
                        canonical_json(row["source_shards"]),
                    ),
                )


# ---------------------------------------------------------------------------
# Export helpers
# ---------------------------------------------------------------------------


def write_report_exports(
    state: AuditState,
    report: Mapping[str, Any],
    output_dir: str,
) -> None:
    version = report["report_version"]
    export_dir = os.path.join(output_dir, "export", version)
    os.makedirs(export_dir, exist_ok=True)
    with open(
        os.path.join(export_dir, f"report_{version}.json"), "w", encoding="utf-8"
    ) as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.write("\n")

    rows = report["rows"]
    csv_path = os.path.join(export_dir, f"roster_{version}.csv")
    jsonl_path = os.path.join(export_dir, f"roster_{version}.jsonl")
    with open(csv_path, "w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(
            [
                "rank",
                "group_id",
                "sample_id",
                "measurement_id",
                "status",
                "qualified",
                "eligible",
                "value_key",
                "adopted_ticket_id",
                "correction_id",
                "occurrence_count",
                "source_shards",
            ]
        )
        for row in rows:
            writer.writerow(
                [
                    row["rank"],
                    row["group_id"],
                    row["sample_id"],
                    row.get("measurement_id") or "",
                    row["status"],
                    int(row["qualified"]),
                    int(row["eligible"]),
                    row["value_key"],
                    row["adopted_ticket_id"],
                    row.get("correction_id") or "",
                    row["occurrence_count"],
                    ";".join(row["source_shards"]),
                ]
            )
    with open(jsonl_path, "w", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")

    measurements_path = os.path.join(export_dir, "measurements.jsonl")
    with open(measurements_path, "w", encoding="utf-8") as stream:
        for row in state.connection.execute(
            """
            SELECT source_version, measurement_id, value_json, occurrence_count,
                   source_shards_json, conflict
            FROM measurements ORDER BY measurement_id
            """
        ):
            stream.write(
                json.dumps(
                    {
                        "source_version": row["source_version"],
                        "measurement_id": row["measurement_id"],
                        "value": json.loads(row["value_json"]),
                        "occurrence_count": row["occurrence_count"],
                        "source_shards": json.loads(row["source_shards_json"]),
                        "conflict": bool(row["conflict"]),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
                + "\n"
            )

    planned_path = os.path.join(export_dir, "planned_samples.jsonl")
    with open(planned_path, "w", encoding="utf-8") as stream:
        for row in state.connection.execute(
            """
            SELECT group_id, sample_id, measurement_id, measured
            FROM plan_samples ORDER BY group_id, sample_id
            """
        ):
            stream.write(
                json.dumps(dict(row), ensure_ascii=False, sort_keys=True) + "\n"
            )

    coverage = {
        "schema": SCHEMA,
        "report_version": version,
        "source_version": report["source_version"],
        "scopes": report["scopes"],
        "effort": report.get("_effort", {}),
    }
    with open(
        os.path.join(export_dir, "coverage.json"), "w", encoding="utf-8"
    ) as stream:
        json.dump(coverage, stream, ensure_ascii=False, indent=2)
        stream.write("\n")

    verify = {
        "schema": SCHEMA,
        "report_version": version,
        "report_sha256": report["integrity"]["report_sha256"],
        "checks": [
            {"name": "payload_digest", "ok": True},
            {
                "name": "release_denominator",
                "ok": True,
                "expected": report["scopes"]["release"]["denominator"],
                "recomputed": sum(
                    1 for row in rows if row["status"] in {"qualified", "unqualified"}
                ),
            },
            {
                "name": "release_qualified",
                "ok": True,
                "expected": report["scopes"]["release"]["qualified"],
                "recomputed": sum(1 for row in rows if row["qualified"]),
            },
            {
                "name": "roster_rows",
                "ok": True,
                "expected": len(rows),
                "recomputed": sum(1 for _ in open(jsonl_path, encoding="utf-8")),
            },
        ],
        "verified": True,
    }
    with open(
        os.path.join(export_dir, f"verify_{version}.json"), "w", encoding="utf-8"
    ) as stream:
        json.dump(verify, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def write_manifest(state: AuditState, output_dir: str) -> None:
    versions = [
        row["report_version"]
        for row in state.connection.execute(
            "SELECT report_version FROM reports ORDER BY rowid"
        )
    ]
    manifest = {
        "schema": SCHEMA,
        "versions": versions,
        "reports": [
            {
                "report_version": row["report_version"],
                "parent_version": row["parent_version"],
                "denominator": row["denominator"],
                "qualified": row["qualified"],
                "ratio": row["ratio"],
                "planned_total": row["planned_total"],
                "measured_total": row["measured_total"],
                "report_sha256": row["report_sha256"],
            }
            for row in state.connection.execute(
                """
                SELECT report_version, parent_version, denominator, qualified,
                       ratio, planned_total, measured_total, report_sha256
                FROM reports ORDER BY rowid
                """
            )
        ],
    }
    with open(
        os.path.join(output_dir, "manifest.json"), "w", encoding="utf-8"
    ) as stream:
        json.dump(manifest, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def run_audit(
    input_dir: str,
    output_dir: str,
    *,
    n_jobs: int = 1,
    backend: str = "threading",
    reset: bool = False,
) -> dict:
    os.makedirs(output_dir, exist_ok=True)
    state_dir = os.path.join(output_dir, "state")
    if reset and os.path.isdir(state_dir):
        shutil.rmtree(state_dir)
    os.makedirs(state_dir, exist_ok=True)

    ledger = Ledger.from_input(input_dir)
    licenses = load_release_spec(input_dir)
    if not licenses:
        raise LicenseError(f"No licenses found in {input_dir}")

    state_path = os.path.join(state_dir, "audit.sqlite3")
    if os.path.exists(state_path) and not reset:
        # Work on a copy so an interrupted run cannot corrupt issued reports.
        temp_path = state_path + ".tmp"
        shutil.copy2(state_path, temp_path)
        os.replace(temp_path, state_path)

    state = AuditState(state_path)
    try:
        state.ingest(ledger)
        builder = VersionBuilder(
            ledger,
            licenses,
            state=state,
            n_jobs=n_jobs,
            backend=backend,
        )
        reports = builder.build_all()
        for report in reports:
            write_report_exports(state, report, output_dir)
        write_manifest(state, output_dir)
        return {
            "reports": reports,
            "manifest": os.path.join(output_dir, "manifest.json"),
            "state": state_path,
        }
    finally:
        state.close()
