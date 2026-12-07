"""Selection and download of artifacts that are safe to publish.

The archive entry point receives two independent sources of truth:

* the pipeline's *actual* job list, as returned by the GitLab API;
* an approved build manifest supplied by the release process.

A job name is not a stable selector.  The same name can describe parallel
matrix jobs (for example one Linux and one Windows build) or a retry of a job
whose artifacts have already been consumed.  The manifest therefore identifies
logical slots by platform, declares which retries are allowed to replace a
job, and records the exact upstream job IDs used by each build result.

This module follows those identifiers instead of re-resolving names.  It
selects a result that is still current, downloads the exact artifacts the
result depends on, and refuses to publish when the manifest has expired,
when a confirmed dependency is missing, when a selected result or dependency
has been superseded, or when a required download is incomplete.
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Protocol

from gitlab import exceptions

__all__ = [
    "AllowedRetry",
    "ArchiveError",
    "ArchiveJob",
    "ArtifactArchive",
    "ArtifactDownloader",
    "BuildDependency",
    "BuildManifest",
    "BuildResult",
    "DownloadAttempt",
    "DownloadReceipt",
    "DownloadRecord",
    "DownloadRequirement",
    "DownloaderNotConfiguredError",
    "GitLabArtifactDownloader",
    "IncompleteDownloadError",
    "InvalidManifestError",
    "ManifestExpiredError",
    "ManifestSlot",
    "MissingDependencyError",
    "NoPublishableResultError",
    "PublishedBundle",
    "SelectedBuild",
    "SlotSelection",
    "StaleResultError",
    "select_publishable_build",
]

UTC = datetime.timezone.utc
SUCCESS_STATUSES = frozenset({"success", "succeeded"})


class ArchiveError(exceptions.GitlabOperationError):
    """Base class for archive selection and publication errors."""


class InvalidManifestError(ArchiveError):
    """The approved build manifest is malformed."""


class ManifestExpiredError(ArchiveError):
    """The approved build manifest is no longer valid."""


class MissingDependencyError(ArchiveError):
    """A confirmed upstream dependency or result job is missing."""


class StaleResultError(ArchiveError):
    """A result or one of its dependencies has been superseded."""


class NoPublishableResultError(ArchiveError):
    """No build result in the manifest can be published.

    ``reasons`` maps each rejected result job ID to a human-readable reason.
    """

    def __init__(self, message: str, reasons: Mapping[int, str] | None = None) -> None:
        super().__init__(message)
        self.reasons = dict(reasons or {})


class IncompleteDownloadError(ArchiveError):
    """A required artifact download has not finished."""

    def __init__(self, message: str, missing: Iterable[int] | None = None) -> None:
        super().__init__(message)
        self.missing = tuple(missing or ())


class DownloaderNotConfiguredError(ArchiveError):
    """No artifact downloader was configured."""


def _coerce_job_id(value: Any, *, field: str = "job_id") -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise InvalidManifestError(f"{field} must be an integer job ID, got {value!r}")
    if isinstance(value, str):
        text = value.strip()
        if not text.isdigit():
            raise InvalidManifestError(
                f"{field} must be an integer job ID, got {value!r}"
            )
        return int(text)
    return int(value)


def _optional_job_id(value: Any, *, field: str) -> int | None:
    if value is None or value == "":
        return None
    return _coerce_job_id(value, field=field)


def _optional_platform(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_datetime(value: Any, *, field: str) -> datetime.datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime.datetime):
        parsed = value
    elif isinstance(value, datetime.date):
        parsed = datetime.datetime(value.year, value.month, value.day)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            parsed = datetime.datetime.fromisoformat(text)
        except ValueError as error:
            raise InvalidManifestError(
                f"{field} is not a valid ISO-8601 date: {value!r}"
            ) from error
    else:
        raise InvalidManifestError(f"{field} is not a valid ISO-8601 date: {value!r}")

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _now_utc(now: datetime.datetime | None = None) -> datetime.datetime:
    if now is None:
        return datetime.datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def _first(data: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
    return None


def _is_non_string_iterable(value: Any) -> bool:
    return isinstance(value, Iterable) and not isinstance(
        value, (str, bytes, bytearray, Mapping)
    )


@dataclasses.dataclass(frozen=True)
class ArchiveJob:
    """A job as it appears in the pipeline's actual job list."""

    id: int
    name: str
    status: str
    platform: str | None = None
    retry_of: int | None = None
    retried: bool = False

    @property
    def succeeded(self) -> bool:
        return self.status.lower() in SUCCESS_STATUSES

    @property
    def superseded(self) -> bool:
        """Whether GitLab already marked this job as retried.

        A job is only actually replaced when the approved manifest lists a
        corresponding :class:`AllowedRetry`; this flag alone is not enough.
        """

        return self.retried

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ArchiveJob:
        job_id = _coerce_job_id(_first(data, "id", "job_id"), field="job id")
        return cls(
            id=job_id,
            name=str(_first(data, "name", "job_name") or ""),
            status=str(data.get("status") or ""),
            platform=_optional_platform(
                _first(data, "platform", "build_platform", "target_platform", "os")
            ),
            retry_of=_optional_job_id(
                _first(data, "retry_of", "retry_of_job_id", "retries_job_id"),
                field="retry_of",
            ),
            retried=bool(data.get("retried", False)),
        )


@dataclasses.dataclass(frozen=True)
class ManifestSlot:
    """A logical platform slot declared by the approved manifest."""

    key: str
    platform: str
    job_name: str | None = None

    @classmethod
    def from_dict(
        cls, data: Mapping[str, Any], *, key: str | None = None
    ) -> ManifestSlot:
        slot_key = key or _first(data, "key", "id", "slot")
        if not slot_key:
            raise InvalidManifestError("manifest slot is missing its key")
        platform = _first(data, "platform", "build_platform", "os")
        if not platform:
            raise InvalidManifestError(f"slot {slot_key!r} is missing its platform")
        return cls(
            key=str(slot_key),
            platform=str(platform),
            job_name=_first(data, "job_name", "job"),
        )


@dataclasses.dataclass(frozen=True)
class AllowedRetry:
    """An explicitly approved retry relation.

    ``retry_job_id`` may replace ``superseded_job_id`` for the given slot.  A
    retry that is not listed here never supersedes an upstream artifact.
    """

    slot: str
    superseded_job_id: int
    retry_job_id: int

    @classmethod
    def from_dict(
        cls, data: Mapping[str, Any], *, default_slot: str | None = None
    ) -> AllowedRetry:
        slot = _first(data, "slot", "key", "logical_slot", "platform")
        slot = str(slot) if slot is not None else default_slot
        if not slot:
            raise InvalidManifestError("allowed retry is missing its slot")
        superseded = _first(
            data,
            "superseded_job_id",
            "replaced_job_id",
            "from_job_id",
            "old_job_id",
            "retry_of",
        )
        retry = _first(
            data,
            "retry_job_id",
            "replacement_job_id",
            "to_job_id",
            "new_job_id",
            "job_id",
        )
        return cls(
            slot=slot,
            superseded_job_id=_coerce_job_id(
                superseded, field="allowed retry superseded job id"
            ),
            retry_job_id=_coerce_job_id(retry, field="allowed retry retry job id"),
        )


@dataclasses.dataclass(frozen=True)
class BuildDependency:
    """An upstream artifact dependency identified by its exact job ID."""

    slot: str
    job_id: int

    @classmethod
    def from_dict(
        cls, data: Mapping[str, Any], *, default_slot: str | None = None
    ) -> BuildDependency:
        slot = _first(data, "slot", "key", "logical_slot", "platform")
        slot = str(slot) if slot is not None else default_slot
        if not slot:
            raise InvalidManifestError("dependency is missing its slot")
        return cls(
            slot=slot,
            job_id=_coerce_job_id(
                _first(data, "job_id", "id", "job"),
                field=f"dependency {slot} job id",
            ),
        )


def _parse_dependencies(raw: Any, *, result_job_id: int) -> tuple[BuildDependency, ...]:
    dependencies: list[BuildDependency] = []
    if raw is None:
        raise InvalidManifestError(
            f"result {result_job_id} does not declare any upstream dependencies"
        )
    if isinstance(raw, Mapping):
        for slot, value in raw.items():
            if isinstance(value, Mapping):
                dependencies.append(
                    BuildDependency.from_dict(value, default_slot=str(slot))
                )
            else:
                dependencies.append(
                    BuildDependency(
                        slot=str(slot),
                        job_id=_coerce_job_id(value, field=f"dependency {slot} job id"),
                    )
                )
    elif _is_non_string_iterable(raw):
        for item in raw:
            if isinstance(item, BuildDependency):
                dependencies.append(item)
            elif isinstance(item, Mapping):
                dependencies.append(BuildDependency.from_dict(item))
            elif _is_non_string_iterable(item):
                values = list(item)
                if len(values) != 2:
                    raise InvalidManifestError(
                        "dependency pairs must contain slot and job ID"
                    )
                dependencies.append(
                    BuildDependency(
                        slot=str(values[0]),
                        job_id=_coerce_job_id(
                            values[1], field=f"dependency {values[0]} job id"
                        ),
                    )
                )
            else:
                raise InvalidManifestError(f"invalid dependency declaration: {item!r}")
    else:
        raise InvalidManifestError(f"invalid dependencies declaration: {raw!r}")

    if not dependencies:
        raise InvalidManifestError(
            f"result {result_job_id} does not declare any upstream dependencies"
        )

    seen: set[str] = set()
    for dependency in dependencies:
        if dependency.slot in seen:
            raise InvalidManifestError(
                f"result {result_job_id} declares duplicate slot {dependency.slot!r}"
            )
        seen.add(dependency.slot)
    return tuple(dependencies)


@dataclasses.dataclass(frozen=True)
class BuildResult:
    """A build result and the exact upstream job IDs it depends on."""

    job_id: int
    version: str
    dependencies: tuple[BuildDependency, ...]

    @classmethod
    def from_dict(
        cls, data: Mapping[str, Any], *, default_version: str | None = None
    ) -> BuildResult:
        job_id = _coerce_job_id(
            _first(data, "job_id", "id", "packaging_job_id"),
            field="result job id",
        )
        version = _first(
            data,
            "version",
            "package_version",
            "artifact_version",
            "build_version",
        )
        version = str(version) if version is not None else default_version
        if not version:
            raise InvalidManifestError(f"result {job_id} is missing its version")
        return cls(
            job_id=job_id,
            version=version,
            dependencies=_parse_dependencies(
                _first(data, "dependencies", "upstream", "needs", "artifacts"),
                result_job_id=job_id,
            ),
        )

    @property
    def dependency_ids(self) -> dict[str, int]:
        return {dependency.slot: dependency.job_id for dependency in self.dependencies}


def _has_retry_keys(data: Mapping[str, Any]) -> bool:
    return any(
        key in data
        for key in (
            "superseded_job_id",
            "replaced_job_id",
            "from_job_id",
            "old_job_id",
            "retry_of",
        )
    )


def _parse_retry_item(value: Any, *, slot: str | None) -> AllowedRetry:
    if isinstance(value, AllowedRetry):
        return value
    if isinstance(value, Mapping):
        return AllowedRetry.from_dict(value, default_slot=slot)
    if _is_non_string_iterable(value):
        values = list(value)
        if len(values) != 2:
            raise InvalidManifestError("allowed retry pairs must contain two job IDs")
        if not slot:
            raise InvalidManifestError("allowed retry pair is missing its slot")
        return AllowedRetry(
            slot=slot,
            superseded_job_id=_coerce_job_id(
                values[0], field="allowed retry superseded job id"
            ),
            retry_job_id=_coerce_job_id(values[1], field="allowed retry retry job id"),
        )
    raise InvalidManifestError(f"invalid allowed retry declaration: {value!r}")


@dataclasses.dataclass(frozen=True)
class BuildManifest:
    """The approved build manifest."""

    slots: tuple[ManifestSlot, ...]
    results: tuple[BuildResult, ...]
    allowed_retries: tuple[AllowedRetry, ...] = ()
    version: str | None = None
    expires_at: datetime.datetime | None = None

    def __post_init__(self) -> None:
        if not self.slots:
            raise InvalidManifestError("manifest does not declare any slots")
        keys: set[str] = set()
        for slot in self.slots:
            if slot.key in keys:
                raise InvalidManifestError(
                    f"manifest declares duplicate slot {slot.key!r}"
                )
            keys.add(slot.key)
        if not self.results:
            raise InvalidManifestError("manifest does not declare any build results")

    @property
    def slot_map(self) -> dict[str, ManifestSlot]:
        return {slot.key: slot for slot in self.slots}

    def is_expired(self, now: datetime.datetime | None = None) -> bool:
        if self.expires_at is None:
            return False
        return _now_utc(now) >= self.expires_at

    def assert_valid(self, now: datetime.datetime | None = None) -> None:
        if self.is_expired(now):
            raise ManifestExpiredError(
                "approved build manifest expired at "
                f"{self.expires_at.isoformat() if self.expires_at else 'unknown'}"
            )

    def superseding_job_id(self, slot: str, job_id: int) -> int | None:
        for retry in self.allowed_retries:
            if retry.slot == slot and retry.superseded_job_id == job_id:
                return retry.retry_job_id
        return None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BuildManifest:
        version_value = _first(data, "version", "release", "build_version")
        version = str(version_value) if version_value is not None else None

        raw_slots = _first(data, "slots", "platforms", "logical_slots")
        if isinstance(raw_slots, Mapping):
            slots = tuple(
                ManifestSlot.from_dict(value, key=str(key))
                for key, value in raw_slots.items()
            )
        elif _is_non_string_iterable(raw_slots):
            slots = tuple(ManifestSlot.from_dict(item) for item in raw_slots)
        else:
            raise InvalidManifestError("manifest slots must be a list or mapping")

        raw_results = _first(data, "results", "builds", "packages")
        if isinstance(raw_results, Mapping):
            results = tuple(
                BuildResult.from_dict(value, default_version=version)
                for value in raw_results.values()
            )
        elif _is_non_string_iterable(raw_results):
            results = tuple(
                BuildResult.from_dict(item, default_version=version)
                for item in raw_results
            )
        else:
            raise InvalidManifestError("manifest results must be a list or mapping")

        retries: list[AllowedRetry] = []

        def add_retries(raw: Any, *, slot: str | None = None) -> None:
            if raw is None:
                return
            if isinstance(raw, Mapping):
                for key, values in raw.items():
                    if slot is not None:
                        # A mapping nested under a slot is a single relation
                        # expressed as {old: new} only when values are scalars.
                        retries.append(_parse_retry_item((key, values), slot=slot))
                        continue

                    slot_key = str(key)
                    if isinstance(values, Mapping):
                        if _has_retry_keys(values):
                            retries.append(
                                AllowedRetry.from_dict(values, default_slot=slot_key)
                            )
                        else:
                            # A slot may map superseded ID to retry ID directly.
                            for old, new in values.items():
                                retries.append(
                                    _parse_retry_item((old, new), slot=slot_key)
                                )
                    elif _is_non_string_iterable(values):
                        for value in values:
                            retries.append(_parse_retry_item(value, slot=slot_key))
                    else:
                        raise InvalidManifestError(
                            "allowed retries mapping must contain relations"
                        )
                return
            if _is_non_string_iterable(raw):
                for value in raw:
                    retries.append(_parse_retry_item(value, slot=slot))
                return
            raise InvalidManifestError(
                f"manifest allowed retries are malformed: {raw!r}"
            )

        add_retries(
            _first(data, "allowed_retries", "retries", "allowed_retry_relations")
        )
        add_retries(_first(data, "slot_retries"))

        return cls(
            slots=slots,
            results=results,
            allowed_retries=tuple(retries),
            version=version,
            expires_at=_parse_datetime(
                _first(data, "expires_at", "expires", "valid_until"),
                field="manifest expires_at",
            ),
        )


@dataclasses.dataclass(frozen=True)
class SlotSelection:
    """The current job resolved for a logical slot."""

    slot: ManifestSlot
    job: ArchiveJob


@dataclasses.dataclass(frozen=True)
class SelectedBuild:
    """A publishable result and the exact jobs selected for its slots."""

    manifest: BuildManifest
    result: BuildResult
    result_job: ArchiveJob
    slots: tuple[SlotSelection, ...]

    @property
    def slot_jobs(self) -> dict[str, ArchiveJob]:
        return {selection.slot.key: selection.job for selection in self.slots}

    @property
    def dependency_job_ids(self) -> dict[str, int]:
        return {selection.slot.key: selection.job.id for selection in self.slots}

    @property
    def platform_job_ids(self) -> dict[str, int]:
        return {selection.slot.platform: selection.job.id for selection in self.slots}

    def job_for_slot(self, slot_key: str) -> ArchiveJob:
        for selection in self.slots:
            if selection.slot.key == slot_key:
                return selection.job
        raise KeyError(slot_key)


def _coerce_jobs(
    jobs: Iterable[ArchiveJob | Mapping[str, Any]],
) -> dict[int, ArchiveJob]:
    result: dict[int, ArchiveJob] = {}
    for job in jobs:
        archive_job = job if isinstance(job, ArchiveJob) else ArchiveJob.from_dict(job)
        if archive_job.id in result:
            raise InvalidManifestError(
                f"actual job list contains duplicate job ID {archive_job.id}"
            )
        result[archive_job.id] = archive_job
    return result


def _validate_slot_job(slot: ManifestSlot, job: ArchiveJob) -> None:
    if job.platform is not None and job.platform != slot.platform:
        raise MissingDependencyError(
            f"job {job.id} has platform {job.platform!r}, "
            f"but slot {slot.key!r} expects {slot.platform!r}"
        )
    if slot.job_name is not None and job.name != slot.job_name:
        raise MissingDependencyError(
            f"job {job.id} is named {job.name!r}, "
            f"but slot {slot.key!r} expects {slot.job_name!r}"
        )


def _select_result(
    manifest: BuildManifest,
    jobs: Mapping[int, ArchiveJob],
    result: BuildResult,
) -> SelectedBuild:
    # Reject a result that the manifest itself marks as superseded, even if
    # its job still exists and succeeded in the actual job list.
    result_job = jobs.get(result.job_id)
    if result_job is None:
        raise MissingDependencyError(f"result job {result.job_id} is missing")
    if not result_job.succeeded:
        raise MissingDependencyError(
            f"result job {result.job_id} has status {result_job.status!r}"
        )

    for retry in manifest.allowed_retries:
        if retry.superseded_job_id != result.job_id:
            continue
        raise StaleResultError(
            f"result job {result.job_id} was superseded by approved retry "
            f"{retry.retry_job_id}"
        )

    slot_map = manifest.slot_map
    selections: list[SlotSelection] = []
    for dependency in result.dependencies:
        slot = slot_map.get(dependency.slot)
        if slot is None:
            raise InvalidManifestError(
                f"result {result.job_id} depends on undeclared slot {dependency.slot!r}"
            )

        job = jobs.get(dependency.job_id)
        if job is None:
            raise MissingDependencyError(
                f"dependency {dependency.slot} job {dependency.job_id} is missing"
            )
        if not job.succeeded:
            raise MissingDependencyError(
                f"dependency {dependency.slot} job {dependency.job_id} has status "
                f"{job.status!r}"
            )
        if manifest.superseding_job_id(dependency.slot, dependency.job_id):
            replacement = manifest.superseding_job_id(
                dependency.slot, dependency.job_id
            )
            raise StaleResultError(
                f"dependency {dependency.slot} job {dependency.job_id} was "
                f"superseded by approved retry {replacement}"
            )
        _validate_slot_job(slot, job)
        selections.append(SlotSelection(slot=slot, job=job))

    return SelectedBuild(
        manifest=manifest,
        result=result,
        result_job=result_job,
        slots=tuple(selections),
    )


def select_publishable_build(
    jobs: Iterable[ArchiveJob | Mapping[str, Any]],
    manifest: BuildManifest | Mapping[str, Any],
    *,
    now: datetime.datetime | None = None,
) -> SelectedBuild:
    """Select the first result in the manifest that is still publishable.

    ``jobs`` is the pipeline's actual job list.  Exact job IDs are mandatory;
    names are only used to verify that a job belongs to its declared slot.

    Raises:
        ManifestExpiredError: The manifest is no longer valid.
        NoPublishableResultError: Every result was rejected.  ``reasons``
            contains the rejection reason for each result job ID.
    """

    if isinstance(manifest, Mapping):
        manifest = BuildManifest.from_dict(manifest)
    manifest.assert_valid(now)
    job_map = _coerce_jobs(jobs)

    reasons: dict[int, str] = {}
    for result in manifest.results:
        try:
            return _select_result(manifest, job_map, result)
        except (MissingDependencyError, StaleResultError) as error:
            reasons[result.job_id] = str(error)

    raise NoPublishableResultError(
        "no build result in the approved manifest can be published",
        reasons=reasons,
    )


class ArtifactDownloader(Protocol):
    """Downloads an artifact archive by its exact job ID."""

    def download(self, job_id: int) -> bytes:
        """Return the complete artifact bytes for ``job_id``."""


class GitLabArtifactDownloader:
    """Artifact downloader backed by a GitLab project.

    The download URL uses the numeric job ID, never the (ambiguous) job name.
    """

    def __init__(self, project: Any, *, chunk_size: int = 1024) -> None:
        self.project = project
        self.chunk_size = chunk_size

    @classmethod
    def from_client(
        cls, gl: Any, project_id: int | str, *, chunk_size: int = 1024
    ) -> GitLabArtifactDownloader:
        return cls(gl.projects.get(project_id), chunk_size=chunk_size)

    def download(self, job_id: int) -> bytes:
        job_id = _coerce_job_id(job_id)
        data = self.project.jobs.download_artifacts(job_id, chunk_size=self.chunk_size)
        if not isinstance(data, bytes):
            raise ArchiveError(
                f"artifact download for job {job_id} did not return bytes"
            )
        return data


@dataclasses.dataclass(frozen=True)
class DownloadRequirement:
    """An artifact that must be complete before the bundle can be published."""

    job_id: int
    role: str
    slot: str | None
    platform: str | None
    package_version: str


@dataclasses.dataclass(frozen=True)
class DownloadAttempt:
    """One attempt at downloading a single job's artifacts."""

    job_id: int
    number: int
    role: str
    complete: bool
    bytes_written: int = 0
    sha256: str | None = None
    error: str | None = None


@dataclasses.dataclass
class DownloadRecord:
    """Ledger entry for one job's artifact download."""

    job_id: int
    role: str
    slot: str | None
    platform: str | None
    package_version: str
    complete: bool = False
    bytes_written: int = 0
    sha256: str | None = None
    attempts: list[DownloadAttempt] = dataclasses.field(default_factory=list)

    def receipt(self) -> DownloadReceipt:
        return DownloadReceipt(
            job_id=self.job_id,
            role=self.role,
            slot=self.slot,
            platform=self.platform,
            package_version=self.package_version,
            complete=self.complete,
            attempts=len(self.attempts),
            bytes_written=self.bytes_written,
            sha256=self.sha256,
        )


@dataclasses.dataclass(frozen=True)
class DownloadReceipt:
    """A traceable record of a real artifact download."""

    job_id: int
    role: str
    slot: str | None
    platform: str | None
    package_version: str
    complete: bool
    attempts: int
    bytes_written: int
    sha256: str | None

    def asdict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class PublishedBundle:
    """A published result together with the artifacts actually consumed."""

    manifest_version: str | None
    package_version: str
    selection: SelectedBuild
    receipts: tuple[DownloadReceipt, ...]
    published_at: datetime.datetime

    @property
    def result_job_id(self) -> int:
        return self.selection.result.job_id

    @property
    def platforms(self) -> dict[str, int]:
        return self.selection.platform_job_ids

    def run_receipt(self) -> dict[str, Any]:
        """Return a receipt traceable to the real downloads.

        Each logical slot exposes its platform and exact job ID; every job
        also has a download receipt with the version and content hash.
        """

        return {
            "manifest_version": self.manifest_version,
            "package_version": self.package_version,
            "result_job_id": self.result_job_id,
            "platforms": {
                selection.slot.key: {
                    "platform": selection.slot.platform,
                    "job_id": selection.job.id,
                    "job_name": selection.job.name,
                }
                for selection in self.selection.slots
            },
            "downloads": [receipt.asdict() for receipt in self.receipts],
            "published_at": self.published_at.isoformat(),
        }


class ArtifactArchive:
    """Stateful archive entry point for one pipeline and one build manifest.

    The archive keeps a download ledger so that repeated attempts can resume,
    and so that build artifacts already consumed for the same package version
    can be reused when a packaging job is retried with the same upstream jobs.
    """

    def __init__(
        self,
        manifest: BuildManifest | Mapping[str, Any],
        jobs: Iterable[ArchiveJob | Mapping[str, Any]],
        *,
        downloader: ArtifactDownloader | None = None,
        clock: Callable[[], datetime.datetime] | None = None,
    ) -> None:
        if isinstance(manifest, Mapping):
            manifest = BuildManifest.from_dict(manifest)
        self.manifest = manifest
        # All time checks use this clock unless an explicit ``now`` is given,
        # which makes expiry behavior testable and consistent for a run.
        self._clock = clock or (lambda: datetime.datetime.now(UTC))
        self._jobs = _coerce_jobs(jobs)
        self.downloader = downloader
        self._records: dict[tuple[int, str, str], DownloadRecord] = {}
        self._published: list[PublishedBundle] = []

    @property
    def jobs(self) -> tuple[ArchiveJob, ...]:
        return tuple(self._jobs.values())

    @property
    def published_bundles(self) -> tuple[PublishedBundle, ...]:
        return tuple(self._published)

    def refresh_jobs(self, jobs: Iterable[ArchiveJob | Mapping[str, Any]]) -> None:
        """Replace the actual job list without discarding download progress."""

        self._jobs = _coerce_jobs(jobs)

    def refresh_manifest(self, manifest: BuildManifest | Mapping[str, Any]) -> None:
        """Replace the approved manifest without discarding downloads.

        This is used when a packaging retry is approved while the build
        artifacts it consumes are already downloaded for the same version.
        """

        if isinstance(manifest, Mapping):
            manifest = BuildManifest.from_dict(manifest)
        self.manifest = manifest

    def _time(self, now: datetime.datetime | None = None) -> datetime.datetime:
        return _now_utc(now if now is not None else self._clock())

    def select(self, *, now: datetime.datetime | None = None) -> SelectedBuild:
        return select_publishable_build(self.jobs, self.manifest, now=self._time(now))

    def validate_manifest(self, *, now: datetime.datetime | None = None) -> None:
        """Raise ``ManifestExpiredError`` when the approval is no longer valid."""

        self.manifest.assert_valid(self._time(now))

    def required_downloads(
        self, selection: SelectedBuild | None = None
    ) -> tuple[DownloadRequirement, ...]:
        if selection is None:
            selection = self.select()
        requirements = [
            DownloadRequirement(
                job_id=slot_selection.job.id,
                role="dependency",
                slot=slot_selection.slot.key,
                platform=slot_selection.slot.platform,
                package_version=selection.result.version,
            )
            for slot_selection in selection.slots
        ]
        requirements.append(
            DownloadRequirement(
                job_id=selection.result.job_id,
                role="result",
                slot=None,
                platform=None,
                package_version=selection.result.version,
            )
        )
        return tuple(requirements)

    def _get_record(
        self, requirement: DownloadRequirement, *, create: bool = True
    ) -> DownloadRecord | None:
        key = (requirement.job_id, requirement.package_version, requirement.role)
        record = self._records.get(key)
        if record is None and create:
            record = DownloadRecord(
                job_id=requirement.job_id,
                role=requirement.role,
                slot=requirement.slot,
                platform=requirement.platform,
                package_version=requirement.package_version,
            )
            self._records[key] = record
        return record

    def _receipt_for(self, requirement: DownloadRequirement) -> DownloadReceipt:
        record = self._get_record(requirement, create=False)
        if record is None:
            raise IncompleteDownloadError(
                f"{requirement.role} job {requirement.job_id} was not downloaded",
                missing=(requirement.job_id,),
            )
        return record.receipt()

    def _download_one(self, requirement: DownloadRequirement) -> DownloadReceipt:
        if self.downloader is None:
            raise DownloaderNotConfiguredError("no artifact downloader is configured")

        record = self._get_record(requirement)
        if record is None:  # pragma: no cover - create=True always returns one
            raise ArchiveError("download ledger entry could not be created")
        if record.complete:
            return record.receipt()

        attempt_number = len(record.attempts) + 1
        try:
            data = self.downloader.download(requirement.job_id)
        except Exception as error:
            record.attempts.append(
                DownloadAttempt(
                    job_id=requirement.job_id,
                    number=attempt_number,
                    role=requirement.role,
                    complete=False,
                    error=f"{type(error).__name__}: {error}",
                )
            )
            raise
        digest = hashlib.sha256(data).hexdigest()
        record.attempts.append(
            DownloadAttempt(
                job_id=requirement.job_id,
                number=attempt_number,
                role=requirement.role,
                complete=True,
                bytes_written=len(data),
                sha256=digest,
            )
        )
        record.complete = True
        record.bytes_written = len(data)
        record.sha256 = digest
        return record.receipt()

    def download(
        self,
        selection: SelectedBuild | None = None,
        *,
        now: datetime.datetime | None = None,
    ) -> tuple[DownloadReceipt, ...]:
        """Download every artifact required by the selected result.

        All required jobs are attempted even if one download fails, so a
        failure in, for example, the Linux retry does not skip the Windows
        artifact or the packaging result.  Completed downloads for the same
        job ID, role, and package version are reused.  A failed download leaves
        its ledger entry incomplete and the failure is re-raised after the
        remaining attempts finish; publishing refuses until it is completed.
        """

        if selection is None:
            selection = self.select(now=now)

        failures: list[BaseException] = []
        for requirement in self.required_downloads(selection):
            try:
                self._download_one(requirement)
            except Exception as error:
                failures.append(error)
        if failures:
            raise failures[0]

        return tuple(
            self._receipt_for(requirement)
            for requirement in self.required_downloads(selection)
        )

    def download_evidence(
        self, job_id: int, *, package_version: str | None = None
    ) -> DownloadReceipt:
        """Retain an artifact that is no longer used, addressed by exact job ID.

        Evidence downloads are never part of a published bundle.  They make
        superseded artifacts auditable without allowing them to be consumed.
        """

        job = self._jobs.get(_coerce_job_id(job_id))
        if job is None:
            raise MissingDependencyError(f"evidence job {job_id} is missing")
        version = package_version or str(
            self.manifest.version or self.select().result.version
        )
        requirement = DownloadRequirement(
            job_id=job.id,
            role="evidence",
            slot=None,
            platform=job.platform,
            package_version=version,
        )
        return self._download_one(requirement)

    def _missing_required(
        self, selection: SelectedBuild
    ) -> tuple[DownloadRequirement, ...]:
        missing: list[DownloadRequirement] = []
        for requirement in self.required_downloads(selection):
            record = self._get_record(requirement, create=False)
            if record is None or not record.complete:
                missing.append(requirement)
        return tuple(missing)

    def publish(
        self,
        selection: SelectedBuild | None = None,
        *,
        now: datetime.datetime | None = None,
    ) -> PublishedBundle:
        """Publish one bundle after re-validating the manifest and downloads.

        Publication is idempotent for the same current result.  When an approved
        retry replaces the result, the replacement is a separate bundle and is
        published once after its own downloads complete.
        """

        now = self._time(now)
        if selection is None:
            selection = self.select(now=now)
        else:
            selection.manifest.assert_valid(now)

        # Re-check the actual jobs so a result that was replaced after the
        # download started cannot be published by accident.
        try:
            current = self.select(now=now)
        except NoPublishableResultError as error:
            raise StaleResultError(
                f"the selected result is no longer publishable: {error}"
            ) from error
        if (
            current.result.job_id != selection.result.job_id
            or current.dependency_job_ids != selection.dependency_job_ids
            or current.result.version != selection.result.version
        ):
            raise StaleResultError(
                "the selected result is no longer current: "
                f"selected {selection.result.job_id} with "
                f"{selection.dependency_job_ids}, current "
                f"{current.result.job_id} with {current.dependency_job_ids}"
            )

        expected_dependency_ids = {
            slot_selection.job.id: slot_selection.slot.key
            for slot_selection in current.slots
        }
        for bundle in self._published:
            dependency_receipts = {
                receipt.job_id: receipt.slot
                for receipt in bundle.receipts
                if receipt.role == "dependency"
            }
            if (
                bundle.result_job_id == current.result.job_id
                and bundle.package_version == current.result.version
                and dependency_receipts == expected_dependency_ids
            ):
                return bundle

        missing = self._missing_required(current)
        if missing:
            raise IncompleteDownloadError(
                "required artifacts are not completely downloaded: "
                + ", ".join(
                    f"{requirement.role} job {requirement.job_id}"
                    for requirement in missing
                ),
                missing=(requirement.job_id for requirement in missing),
            )

        receipts = tuple(
            self._receipt_for(requirement)
            for requirement in self.required_downloads(current)
        )
        bundle = PublishedBundle(
            manifest_version=self.manifest.version,
            package_version=current.result.version,
            selection=current,
            receipts=receipts,
            published_at=now,
        )
        self._published.append(bundle)
        return bundle

    def run(self, *, now: datetime.datetime | None = None) -> PublishedBundle:
        """Select, download, and publish the current result in one call."""

        selection = self.select(now=now)
        self.download(selection, now=now)
        return self.publish(selection, now=now)
