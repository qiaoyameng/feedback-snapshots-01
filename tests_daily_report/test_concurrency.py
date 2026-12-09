"""Concurrency and atomic-publication invariants.

The historical bug wrote the two day accounts of a cross-day revision as
separate documents, so during the write two readers could observe day A
from the new version and day B from the old one.  Our publication protocol
inserts one complete immutable version and flips a single head pointer, so
every reader always sees a complete grid from one version.
"""

from __future__ import annotations

import threading
import time

from daily_report.model import DayAccount
from daily_report.service import DailyReportService
from daily_report.store import MemoryStore


def _make_cell(device: str, day: str, covered_ms: int, version_tag: str) -> DayAccount:
    from datetime import datetime, timezone

    start = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 1, 2, 0, 0, tzinfo=timezone.utc)
    return DayAccount(
        device_id=device,
        shift_date=day,
        timezone="UTC",
        anchor_hour=0,
        anchor_minute=0,
        window_start_utc=start,
        window_end_utc=end,
        window_ms=86_400_000,
        covered_ms=covered_ms,
        explicit_downtime_ms=0,
        unobserved_ms=86_400_000 - covered_ms,
        raw_observation_ms=covered_ms,
        duplicated_ms=0,
        observation_segment_count=1,
        effective_observation_count=1,
        basis_fingerprint=version_tag,
    )


def _two_day_grid(tag: str, covered: int) -> dict:
    return {
        ("dev-1", "2026-01-01"): _make_cell("dev-1", "2026-01-01", covered, tag),
        ("dev-1", "2026-01-02"): _make_cell("dev-1", "2026-01-02", covered, tag),
    }


def test_concurrent_readers_never_see_mixed_day_versions() -> None:
    store = MemoryStore()
    service = DailyReportService(store)
    service.register_device("dev-1", timezone="UTC")

    stop = threading.Event()
    violations: list[str] = []
    observed_versions: set[str] = set()

    def reader() -> None:
        while not stop.is_set():
            version = service.current_version()
            if version is None:
                continue
            dates = {account.shift_date for account in version.accounts}
            if dates != {"2026-01-01", "2026-01-02"}:
                violations.append(f"incomplete version {version.version_id}: {dates}")
            # Every cell in the read grid comes from the same version object.
            grid = service.current_grid()
            if len(grid) == 2:
                fingerprints = {cell.basis_fingerprint for cell in grid.values()}
                observed_versions.add(version.version_id)
                if len(fingerprints) != 1:
                    violations.append(f"mixed cells in {version.version_id}: {fingerprints}")

    readers = [threading.Thread(target=reader, daemon=True) for _ in range(8)]
    for thread in readers:
        thread.start()

    try:
        for i in range(60):
            grid = _two_day_grid(f"rev-{i}", 3_600_000 + i * 1000)
            service.sign_grid(
                grid,
                signer="writer",
                revision_id=f"crossday-rev-{i}",
            )
            time.sleep(0.002)
    finally:
        stop.set()
        for thread in readers:
            thread.join(timeout=5)

    assert not violations, violations[:5]
    assert len(observed_versions) > 1


def test_readers_during_head_flip_see_only_complete_versions() -> None:
    """Widen the window between version insert and head flip with a barrier."""
    store = MemoryStore()
    service = DailyReportService(store)
    service.register_device("dev-1", timezone="UTC")

    v0 = service.sign_grid(_two_day_grid("v0", 1_000_000), revision_id="r0")
    assert service.current_version().version_id == v0.version_id

    flip_entered = threading.Event()
    release_flip = threading.Event()
    original_publish = store.publish_head

    def slow_publish(version_id: str, revision_id=None) -> None:
        flip_entered.set()
        release_flip.wait(timeout=5)
        original_publish(version_id, revision_id)

    store.publish_head = slow_publish  # type: ignore[method-assign]

    new_grid = _two_day_grid("v1", 2_000_000)
    writer_error: list[BaseException] = []

    def writer() -> None:
        try:
            service.sign_grid(new_grid, revision_id="r1")
        except BaseException as exc:  # pragma: no cover - reported below
            writer_error.append(exc)

    writer_thread = threading.Thread(target=writer)
    writer_thread.start()
    assert flip_entered.wait(timeout=5)

    # While the flip is pending, readers must still resolve the old complete
    # head (the new version exists but is not published yet).
    for _ in range(20):
        current = service.current_version()
        assert current.version_id == v0.version_id
        assert {a.shift_date for a in current.accounts} == {"2026-01-01", "2026-01-02"}
        time.sleep(0.001)

    release_flip.set()
    writer_thread.join(timeout=5)
    assert not writer_error
    assert service.current_version().revision_id == "r1"
    assert service.current_version().account("dev-1", "2026-01-01").covered_ms == 2_000_000


def test_cas_head_fences_stale_publisher() -> None:
    store = MemoryStore()
    service = DailyReportService(store)
    service.register_device("dev-1")
    v1 = service.sign_grid(_two_day_grid("v1", 1), revision_id="r1")
    v2 = service.sign_grid(_two_day_grid("v2", 2), revision_id="r2")
    # A publisher holding the stale v1 base loses the CAS.
    ok = store.cas_head(v1.version_id, v2.version_id, "r2")
    assert ok is False
    assert store.get_head_version_id() == v2.version_id
    # CAS with the current base succeeds.
    v3 = service.sign_grid(_two_day_grid("v3", 3), revision_id="r3", publish=False)
    ok = store.cas_head(v2.version_id, v3.version_id, "r3")
    assert ok is True
    assert store.get_head_version_id() == v3.version_id
