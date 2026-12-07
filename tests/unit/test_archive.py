from __future__ import annotations

import datetime
from typing import Any

import pytest
import responses

from gitlab import Gitlab
from gitlab.archive import (
    ArtifactArchive,
    BuildManifest,
    GitLabArtifactDownloader,
    DownloadReceipt,
    IncompleteDownloadError,
    InvalidManifestError,
    ManifestExpiredError,
    NoPublishableResultError,
    StaleResultError,
    select_publishable_build,
)

UTC = datetime.timezone.utc


def job(
    job_id: int,
    name: str,
    status: str = "success",
    platform: str | None = None,
    retry_of: int | None = None,
    retried: bool = False,
) -> dict[str, Any]:
    return {
        "id": job_id,
        "name": name,
        "status": status,
        "platform": platform,
        "retry_of": retry_of,
        "retried": retried,
    }


def build_pipeline(include_retry: bool = True) -> list[dict[str, Any]]:
    """The actual job list described by the scenario.

    Linux build 10 and Windows build 20 share the name ``build``.  Linux 11 is
    an approved retry of 10.  Packaging 31 depends on 10 and 20, while 32
    depends on 11 and 20.
    """

    jobs = [
        job(10, "build", platform="linux", retried=include_retry),
        job(20, "build", platform="windows"),
        job(31, "package", platform="linux", retried=include_retry),
        job(32, "package", platform="linux"),
    ]
    if include_retry:
        jobs.append(job(11, "build", platform="linux", retry_of=10))
    return jobs


def release_manifest(
    *, expires_at: str | None = "2026-12-31T23:59:59Z"
) -> dict[str, Any]:
    return {
        "version": "1.4.0",
        "expires_at": expires_at,
        "slots": {
            "linux": {"platform": "linux", "job_name": "build"},
            "windows": {"platform": "windows", "job_name": "build"},
        },
        "allowed_retries": {"linux": [{"superseded_job_id": 10, "retry_job_id": 11}]},
        "results": [
            {"job_id": 31, "dependencies": {"linux": 10, "windows": 20}},
            {"job_id": 32, "dependencies": {"linux": 11, "windows": 20}},
        ],
    }


class RecordingDownloader:
    def __init__(
        self,
        fail_job_ids: set[int] | None = None,
        payload: dict[int, bytes] | None = None,
    ) -> None:
        self.fail_job_ids = fail_job_ids or set()
        self.payload = payload or {}
        self.calls: list[int] = []

    def download(self, job_id: int) -> bytes:
        self.calls.append(job_id)
        if job_id in self.fail_job_ids:
            raise ConnectionError(f"download of job {job_id} was interrupted")
        return self.payload.get(job_id, f"artifact-{job_id}".encode())


def test_selects_current_package_not_superseded_one() -> None:
    now = datetime.datetime(2026, 12, 8, tzinfo=UTC)
    selection = select_publishable_build(build_pipeline(), release_manifest(), now=now)

    assert selection.result.job_id == 32
    assert selection.dependency_job_ids == {"linux": 11, "windows": 20}


def test_dependency_ids_win_over_ambiguous_job_names() -> None:
    now = datetime.datetime(2026, 12, 8, tzinfo=UTC)
    selection = select_publishable_build(build_pipeline(), release_manifest(), now=now)

    assert selection.slot_jobs["linux"].name == "build"
    assert selection.slot_jobs["windows"].name == "build"
    assert selection.slot_jobs["linux"].id == 11
    assert selection.slot_jobs["windows"].id == 20


def test_superseded_result_is_skipped() -> None:
    manifest = release_manifest()
    manifest["results"] = [
        {"job_id": 31, "dependencies": {"linux": 10, "windows": 20}},
        {"job_id": 32, "dependencies": {"linux": 11, "windows": 20}},
    ]
    manifest["allowed_retries"] = {
        "linux": {"10": "11"},
        "package": {"31": "32"},
    }

    selection = select_publishable_build(
        build_pipeline(), manifest, now=datetime.datetime(2026, 12, 8, tzinfo=UTC)
    )

    assert selection.result.job_id == 32
    assert selection.result.version == "1.4.0"


def test_superseded_result_is_rejected_with_reason() -> None:
    manifest = release_manifest()
    manifest["results"] = [
        {"job_id": 31, "dependencies": {"linux": 10, "windows": 20}},
    ]

    with pytest.raises(NoPublishableResultError) as error:
        select_publishable_build(
            build_pipeline(), manifest, now=datetime.datetime(2026, 12, 8, tzinfo=UTC)
        )

    assert 31 in error.value.reasons
    assert "superseded" in error.value.reasons[31]


def test_refuses_when_exact_dependency_job_is_missing() -> None:
    manifest = release_manifest()
    manifest["results"] = [{"job_id": 32, "dependencies": {"linux": 11, "windows": 20}}]
    jobs = [entry for entry in build_pipeline() if entry["id"] != 11]

    with pytest.raises(NoPublishableResultError) as error:
        select_publishable_build(
            jobs, manifest, now=datetime.datetime(2026, 12, 8, tzinfo=UTC)
        )

    assert 32 in error.value.reasons
    assert "job 11 is missing" in error.value.reasons[32]


def test_refuses_when_a_dependency_is_not_successful() -> None:
    manifest = release_manifest()
    manifest["results"] = [{"job_id": 32, "dependencies": {"linux": 11, "windows": 20}}]
    jobs = [entry for entry in build_pipeline() if entry["id"] != 20]
    jobs.append(job(20, "build", status="running", platform="windows"))

    with pytest.raises(NoPublishableResultError) as error:
        select_publishable_build(
            jobs, manifest, now=datetime.datetime(2026, 12, 8, tzinfo=UTC)
        )

    assert "windows job 20" in error.value.reasons[32]


def test_refuses_expired_manifest_even_when_everything_succeeded() -> None:
    with pytest.raises(ManifestExpiredError):
        select_publishable_build(
            build_pipeline(),
            release_manifest(expires_at="2026-12-07T00:00:00Z"),
            now=datetime.datetime(2026, 12, 8, tzinfo=UTC),
        )


def test_manifest_expiry_is_inclusive_of_expiry_instant() -> None:
    manifest = BuildManifest.from_dict(
        release_manifest(expires_at="2026-12-08T00:00:00Z")
    )
    assert manifest.is_expired(datetime.datetime(2026, 12, 8, 0, 0, 0, tzinfo=UTC))


def test_rejects_malformed_job_id_in_manifest() -> None:
    manifest = release_manifest()
    manifest["results"][0]["job_id"] = "package"

    with pytest.raises(InvalidManifestError, match="integer job ID"):
        BuildManifest.from_dict(manifest)


def test_expiry_is_rechecked_after_a_long_download() -> None:
    archive = ArtifactArchive(
        release_manifest(expires_at="2026-12-08T00:30:00Z"),
        build_pipeline(),
        downloader=RecordingDownloader(),
    )
    early = datetime.datetime(2026, 12, 8, 0, 0, tzinfo=UTC)
    selection = archive.select(now=early)
    archive.download(selection, now=early)

    late = datetime.datetime(2026, 12, 8, 1, 0, tzinfo=UTC)
    with pytest.raises(ManifestExpiredError):
        archive.publish(selection, now=late)
    assert archive.published_bundles == ()


def test_interrupted_download_blocks_publish_until_it_completes() -> None:
    downloader = RecordingDownloader(fail_job_ids={11})
    archive = ArtifactArchive(
        release_manifest(), build_pipeline(), downloader=downloader
    )

    now = datetime.datetime(2026, 12, 8, tzinfo=UTC)
    selection = archive.select(now=now)
    with pytest.raises(ConnectionError):
        archive.download(selection, now=now)

    with pytest.raises(IncompleteDownloadError) as error:
        archive.publish(selection, now=now)
    assert 11 in error.value.missing

    # The interrupted Linux retry does not prevent the Windows build or
    # packaging result from arriving, but they cannot make the set publishable.
    assert downloader.calls == [11, 20, 32]

    downloader.fail_job_ids.clear()
    receipts = archive.download(selection, now=now)
    assert {receipt.job_id for receipt in receipts} == {11, 20, 32}
    assert downloader.calls == [11, 20, 32, 11]

    bundle = archive.publish(selection, now=now)
    assert bundle.package_version == "1.4.0"
    assert {receipt.job_id for receipt in bundle.receipts} == {11, 20, 32}


def test_publish_is_idempotent_for_the_same_current_result() -> None:
    archive = ArtifactArchive(
        release_manifest(), build_pipeline(), downloader=RecordingDownloader()
    )
    now = datetime.datetime(2026, 12, 8, tzinfo=UTC)
    selection = archive.select(now=now)
    archive.download(selection, now=now)

    first = archive.publish(selection, now=now)
    second = archive.publish(now=now)

    assert first is second
    assert len(archive.published_bundles) == 1


def test_publish_refuses_when_result_got_superseded_after_download() -> None:
    archive = ArtifactArchive(
        release_manifest(), build_pipeline(), downloader=RecordingDownloader()
    )
    now = datetime.datetime(2026, 12, 8, tzinfo=UTC)
    selection = archive.select(now=now)
    archive.download(selection, now=now)

    manifest = release_manifest()
    manifest["allowed_retries"] = {
        "linux": [{"superseded_job_id": 10, "retry_job_id": 11}],
        "package": [{"superseded_job_id": 31, "retry_job_id": 33}],
    }
    manifest["results"] = [
        {"job_id": 31, "dependencies": {"linux": 10, "windows": 20}},
        {"job_id": 33, "dependencies": {"linux": 11, "windows": 20}},
    ]
    archive.refresh_manifest(manifest)
    # A later actual job list adds the packaging retry 33; result 33 now
    # becomes current and the previously downloaded result 32 is stale.
    archive.refresh_jobs(
        [
            job(32, "package", platform="linux", retried=True),
            *[entry for entry in build_pipeline() if entry["id"] not in (31, 32)],
            job(33, "package", platform="linux", retry_of=32),
        ]
    )

    with pytest.raises(StaleResultError):
        archive.publish(selection, now=now)


def test_package_retry_reuses_consumed_build_artifacts() -> None:
    downloader = RecordingDownloader()
    now = datetime.datetime(2026, 12, 8, tzinfo=UTC)

    archive = ArtifactArchive(
        release_manifest(), build_pipeline(), downloader=downloader
    )
    selection = archive.select(now=now)
    archive.download(selection, now=now)
    first = archive.publish(selection, now=now)
    assert {receipt.job_id for receipt in first.receipts} == {11, 20, 32}

    # A packaging retry 33 is approved; it keeps using Linux 11 and Windows 20.
    retried_manifest = release_manifest()
    retried_manifest["allowed_retries"] = {
        "linux": [{"superseded_job_id": 10, "retry_job_id": 11}],
        "package": [{"superseded_job_id": 32, "retry_job_id": 33}],
    }
    retried_manifest["results"] = [
        {"job_id": 33, "dependencies": {"linux": 11, "windows": 20}},
    ]
    archive.refresh_manifest(retried_manifest)
    archive.refresh_jobs(
        [
            job(32, "package", platform="linux", retried=True),
            *[entry for entry in build_pipeline() if entry["id"] not in (31, 32)],
            job(33, "package", platform="linux", retry_of=32),
        ]
    )

    # The same build artifacts are consumed, so only the new result is fetched.
    selection = archive.select(now=now)
    archive.download(selection, now=now)
    assert downloader.calls.count(11) == 1
    assert downloader.calls.count(20) == 1
    assert 33 in downloader.calls

    bundle = archive.publish(selection, now=now)
    assert bundle.result_job_id == 33
    assert {receipt.job_id for receipt in bundle.receipts} == {11, 20, 33}


def test_downloader_uses_artifacts_endpoint_with_exact_job_id() -> None:
    url = "http://localhost/api/v4/projects/1/jobs/11/artifacts"

    gl = Gitlab("http://localhost", private_token="private_token")
    project = gl.projects.get(1, lazy=True)
    with responses.RequestsMock() as rsps:
        rsps.add(
            method=responses.GET,
            url=url,
            body=b"artifact-11",
            content_type="application/octet-stream",
            status=200,
        )
        artifacts = GitLabArtifactDownloader(project).download(11)
        assert [call.request.url for call in rsps.calls] == [url]

    assert artifacts == b"artifact-11"


def test_manifest_without_expiry_remains_valid() -> None:
    manifest = release_manifest(expires_at=None)
    selection = select_publishable_build(
        build_pipeline(), manifest, now=datetime.datetime(2026, 12, 8, tzinfo=UTC)
    )
    assert selection.result.job_id == 32


def test_one_shot_run_selects_downloads_and_publishes_once() -> None:
    archive = ArtifactArchive(
        release_manifest(), build_pipeline(), downloader=RecordingDownloader()
    )
    now = datetime.datetime(2026, 12, 8, tzinfo=UTC)

    bundle = archive.run(now=now)
    assert bundle.result_job_id == 32
    assert {receipt.job_id for receipt in bundle.receipts} == {11, 20, 32}

    assert archive.run(now=now) is bundle


def test_run_receipt_traces_platforms_and_real_downloads() -> None:
    archive = ArtifactArchive(
        release_manifest(), build_pipeline(), downloader=RecordingDownloader()
    )
    now = datetime.datetime(2026, 12, 8, tzinfo=UTC)
    selection = archive.select(now=now)
    archive.download(selection, now=now)
    bundle = archive.publish(selection, now=now)

    receipt = bundle.run_receipt()

    assert receipt["package_version"] == "1.4.0"
    assert receipt["result_job_id"] == 32
    assert receipt["platforms"]["linux"]["platform"] == "linux"
    assert receipt["platforms"]["linux"]["job_id"] == 11
    assert receipt["platforms"]["windows"]["platform"] == "windows"
    assert receipt["platforms"]["windows"]["job_id"] == 20
    downloads = {entry["job_id"]: entry for entry in receipt["downloads"]}
    assert set(downloads) == {11, 20, 32}
    assert all(entry["complete"] for entry in downloads.values())
    assert all(entry["bytes_written"] > 0 for entry in downloads.values())
    assert downloads[11]["platform"] == "linux"
    assert downloads[20]["platform"] == "windows"


def test_evidence_download_uses_exact_job_id_and_is_not_published() -> None:
    downloader = RecordingDownloader()
    archive = ArtifactArchive(
        release_manifest(), build_pipeline(), downloader=downloader
    )
    now = datetime.datetime(2026, 12, 8, tzinfo=UTC)
    evidence = archive.download_evidence(10, package_version="1.4.0")

    assert isinstance(evidence, DownloadReceipt)
    assert evidence.job_id == 10
    assert evidence.role == "evidence"
    assert downloader.calls == [10]

    selection = archive.select(now=now)
    archive.download(selection, now=now)
    bundle = archive.publish(selection, now=now)
    assert 10 not in {receipt.job_id for receipt in bundle.receipts}


def test_retry_only_supersedes_when_manifest_approves_it() -> None:
    manifest = release_manifest()
    del manifest["allowed_retries"]
    manifest["results"] = [
        {"job_id": 31, "dependencies": {"linux": 10, "windows": 20}},
    ]

    selection = select_publishable_build(
        build_pipeline(), manifest, now=datetime.datetime(2026, 12, 8, tzinfo=UTC)
    )

    assert selection.result.job_id == 31
    assert selection.dependency_job_ids == {"linux": 10, "windows": 20}


def test_dependency_cannot_be_substituted_by_a_same_name_job() -> None:
    manifest = release_manifest()
    manifest["results"] = [{"job_id": 32, "dependencies": {"linux": 11, "windows": 20}}]

    # The Windows slot's job is present, but only the Linux job carries the
    # Windows platform.  Names alone must not make it a valid dependency.
    jobs = build_pipeline()
    for entry in jobs:
        if entry["id"] == 20:
            entry["platform"] = "linux"

    with pytest.raises(NoPublishableResultError) as error:
        select_publishable_build(
            jobs, manifest, now=datetime.datetime(2026, 12, 8, tzinfo=UTC)
        )

    assert "expects 'windows'" in error.value.reasons[32]
