"""Generate the offline scrape archives used by the report.

Every ``.txt`` file is produced by a real ``prometheus_client`` Histogram (the
same exposition body a client would serve at ``/metrics``) and then re-read by
the report loader. The event lists encode the task scenario exactly:

* W1 (2026-12-01 00:00-01:00 UTC), threshold 0.25 s:
  old station in milliseconds has 10 orders with cumulative 4 at le=200 ms and
  8 at le=300 ms (no 250 ms tier) -> provable [4, 8];
  new station in seconds has 8 orders with exactly 5 at le=0.25 -> exact 5;
  joint therefore only provable as [9, 13].
* Bundle b02 is a late certified 250 ms tier for the same W1 segment proving
  6 orders <= 250 ms -> old exact 6 and joint exact 11.
* W2 (2026-12-02 09:00-10:00 UTC): the new station changes process identity
  mid-window and the 09:30 scrape is missing; head/tail buckets still grow but
  the cross-break delta is rejected. The old station is complete and clean.
* W3 (2026-12-03): a single old-station window added later; it never touches
  the two-station periods, so prior editions keep their calibration.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from prometheus_client import CollectorRegistry, Gauge, Histogram, generate_latest

from .scrapeio import bundles_root
from .util import sha256_bytes

OLD_METRIC = "factory_wait_duration_ms"
NEW_METRIC = "factory_wait_duration_seconds"

OLD_BUCKETS_MS = [100, 200, 300, 500, 1000, 2000]
OLD_CERT_BUCKETS_MS = [100, 200, 250, 300, 500, 1000, 2000]
NEW_BUCKETS_S = [0.05, 0.1, 0.25, 0.5, 1.0, 2.0]

W1_OLD_EVENTS_MS = [80, 150, 199, 200, 201, 249, 299, 300, 420, 850]
W1_OLD_BATCHES_MS = [
    W1_OLD_EVENTS_MS[:5],   # by 00:30
    W1_OLD_EVENTS_MS[5:],   # by 01:00
]
W1_NEW_EVENTS_S = [0.02, 0.08, 0.12, 0.2, 0.25, 0.31, 0.6, 1.4]
W1_NEW_BATCHES_S = [
    W1_NEW_EVENTS_S[:4],
    W1_NEW_EVENTS_S[4:],
]

W2_OLD_BATCHES_MS = [
    [120, 210, 350],        # 09:00-09:10
    [180, 260],             # 09:10-09:20
    [90, 150, 250, 400],    # 09:20-09:30
    [100, 220],             # 09:30-09:40
    [280],                  # 09:40-09:50
    [290],                  # 09:50-10:00
]
W2_NEW_P1_BATCHES_S = [
    [0.03, 0.12, 0.22, 0.6],   # 09:00-09:10
    [0.08, 0.25, 0.45],        # 09:10-09:20
]
W2_NEW_P2_OPENING_S = [0.08, 0.2, 0.3, 0.6]   # 09:25 restart - 09:40 capture
W2_NEW_P2_BATCHES_S = [
    [0.12, 0.25, 0.4],         # 09:40-09:50
    [0.05, 0.35],              # 09:50-10:00
]

W3_OLD_BATCHES_MS = [
    [120, 200, 240],           # by 09:30
    [260, 350, 600],           # by 10:00
]


def epoch_of(iso_value: str) -> float:
    return datetime.fromisoformat(iso_value.replace("Z", "+00:00")).timestamp()


@dataclass
class ChainWriter:
    bundle_dir: Path
    metric: str
    documentation: str
    station: str
    buckets: list[float]
    identity_at: str
    entries: list[dict[str, Any]] = field(default_factory=list)
    registry: CollectorRegistry = field(default_factory=CollectorRegistry)
    histogram: Histogram | None = None
    identity_gauge: Gauge | None = None

    def __post_init__(self) -> None:
        self.histogram = Histogram(
            self.metric,
            self.documentation,
            labelnames=["station"],
            buckets=list(self.buckets),
            registry=self.registry,
        )
        self.histogram.labels(station=self.station)
        self.identity_gauge = Gauge(
            "process_start_time_seconds",
            "Start time of the process since unix epoch in seconds.",
            registry=self.registry,
        )
        self.identity_gauge.set(epoch_of(self.identity_at))

    def observe(self, values: list[float]) -> None:
        child = self.histogram.labels(station=self.station)
        for value in values:
            child.observe(value)

    def write_snapshot(
        self,
        relative_path: str,
        captured_at: str,
        period: str,
        role: str = "scrape",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = generate_latest(self.registry)
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        target = self.bundle_dir / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        entry: dict[str, Any] = {
            "path": relative_path,
            "metric": self.metric,
            "station": self.station,
            "period": period,
            "captured_at": captured_at,
            "role": role,
            "identity_at": self.identity_at,
            "sha256": sha256_bytes(payload),
        }
        if extra:
            entry.update(extra)
        self.entries.append(entry)
        return entry


def timestamp_slots(day: str, hour: int, minute_starts: list[int]) -> list[str]:
    return [f"{day}T{hour:02d}:{minute:02d}:00Z" for minute in minute_starts]


def write_bundle_manifest(
    bundle_dir: Path,
    bundle_id: str,
    title: str,
    description: str,
    created_at: str,
    entries: list[dict[str, Any]],
    extra: dict[str, Any] | None = None,
) -> None:
    manifest: dict[str, Any] = {
        "bundle_id": bundle_id,
        "title": title,
        "description": description,
        "created_at": created_at,
        "format": "prometheus-text-exposition",
        "generator": "waiting_report.fixtures via prometheus_client.Histogram + generate_latest",
        "files": entries,
    }
    if extra:
        manifest.update(extra)
    (bundle_dir / "bundle.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def generate_b01(base: Path) -> None:
    bundle_dir = base / "b01-w1-interval"
    entries: list[dict[str, Any]] = []

    old = ChainWriter(
        bundle_dir=bundle_dir,
        metric=OLD_METRIC,
        documentation="Waiting time of completed factory work orders (milliseconds).",
        station="old-mill",
        buckets=OLD_BUCKETS_MS,
        identity_at="2026-12-01T00:00:00Z",
        entries=entries,
    )
    old.write_snapshot(
        "old-mill/2026-12-01/w1/20261201T000000Z.txt",
        "2026-12-01T00:00:00Z", "w1-20261201",
    )
    old.observe(W1_OLD_BATCHES_MS[0])
    old.write_snapshot(
        "old-mill/2026-12-01/w1/20261201T003000Z.txt",
        "2026-12-01T00:30:00Z", "w1-20261201",
    )
    old.observe(W1_OLD_BATCHES_MS[1])
    old.write_snapshot(
        "old-mill/2026-12-01/w1/20261201T010000Z.txt",
        "2026-12-01T01:00:00Z", "w1-20261201",
    )

    new = ChainWriter(
        bundle_dir=bundle_dir,
        metric=NEW_METRIC,
        documentation="Waiting time of completed factory work orders (seconds).",
        station="new-line",
        buckets=NEW_BUCKETS_S,
        identity_at="2026-12-01T00:00:00Z",
        entries=entries,
    )
    new.write_snapshot(
        "new-line/2026-12-01/w1/20261201T000000Z.txt",
        "2026-12-01T00:00:00Z", "w1-20261201",
    )
    new.observe(W1_NEW_BATCHES_S[0])
    new.write_snapshot(
        "new-line/2026-12-01/w1/20261201T003000Z.txt",
        "2026-12-01T00:30:00Z", "w1-20261201",
    )
    new.observe(W1_NEW_BATCHES_S[1])
    new.write_snapshot(
        "new-line/2026-12-01/w1/20261201T010000Z.txt",
        "2026-12-01T01:00:00Z", "w1-20261201",
    )

    write_bundle_manifest(
        bundle_dir,
        "b01-w1-interval",
        "W1 两站常规桶离线抓取（旧站无 250ms 阈值档）",
        "2026-12-01 排名时段 W1 的三拍抓取；旧站毫秒桶缺少 250ms 对齐档，"
        "0.25s 阈值只能由 200ms/300ms 两档夹住。",
        "2026-12-01T01:05:00Z",
        entries,
        extra={"cadence_seconds": 1800},
    )


def generate_b02(base: Path) -> None:
    bundle_dir = base / "b02-w1-cert250"
    entries: list[dict[str, Any]] = []
    certified = ChainWriter(
        bundle_dir=bundle_dir,
        metric=OLD_METRIC,
        documentation="Waiting time of completed factory work orders (milliseconds).",
        station="old-mill",
        buckets=OLD_CERT_BUCKETS_MS,
        identity_at="2026-12-01T00:00:00Z",
        entries=entries,
    )
    certified.observe(W1_OLD_EVENTS_MS)
    certified.write_snapshot(
        "old-mill/2026-12-01/w1/certified-250ms-20261201T020000Z.txt",
        "2026-12-01T02:00:00Z",
        "w1-20261201",
        role="certified_profile",
        extra={
            "arrived_at": "2026-12-01T02:00:00Z",
            "applies_to_period": "w1-20261201",
            "applies_to_segment": "w1-main",
            "note": "晚到的更完整 250ms 认证档，证明同段 <=250ms 为 6 件。",
        },
    )
    write_bundle_manifest(
        bundle_dir,
        "b02-w1-cert250",
        "W1 旧站晚到的 250ms 认证档",
        "对同一 W1 段补充含 le=250 的认证直方图；与 b01 常规档的 _count=10、"
        "le=200 累计 4、le=300 累计 8 完全一致。",
        "2026-12-01T02:05:00Z",
        entries,
    )


def generate_b03(base: Path) -> None:
    bundle_dir = base / "b03-w2-break"
    entries: list[dict[str, Any]] = []
    slots = timestamp_slots("2026-12-02", 9, [0, 10, 20, 30, 40, 50]) + ["2026-12-02T10:00:00Z"]
    file_stems = ["20261202T090000Z", "20261202T091000Z", "20261202T092000Z",
                  "20261202T093000Z", "20261202T094000Z", "20261202T095000Z",
                  "20261202T100000Z"]

    old = ChainWriter(
        bundle_dir=bundle_dir,
        metric=OLD_METRIC,
        documentation="Waiting time of completed factory work orders (milliseconds).",
        station="old-mill",
        buckets=OLD_BUCKETS_MS,
        identity_at="2026-12-02T08:00:00Z",
        entries=entries,
    )
    old.write_snapshot(
        f"old-mill/2026-12-02/w2/{file_stems[0]}.txt", slots[0], "w2-20261202"
    )
    for batch_index, batch in enumerate(W2_OLD_BATCHES_MS):
        old.observe(batch)
        slot_index = batch_index + 1
        old.write_snapshot(
            f"old-mill/2026-12-02/w2/{file_stems[slot_index]}.txt",
            slots[slot_index], "w2-20261202",
        )

    p1 = ChainWriter(
        bundle_dir=bundle_dir,
        metric=NEW_METRIC,
        documentation="Waiting time of completed factory work orders (seconds).",
        station="new-line",
        buckets=NEW_BUCKETS_S,
        identity_at="2026-12-02T09:00:00Z",
        entries=entries,
    )
    p1.write_snapshot(
        f"new-line/2026-12-02/w2/{file_stems[0]}.txt", slots[0], "w2-20261202"
    )
    p1.observe(W2_NEW_P1_BATCHES_S[0])
    p1.write_snapshot(
        f"new-line/2026-12-02/w2/{file_stems[1]}.txt", slots[1], "w2-20261202"
    )
    p1.observe(W2_NEW_P1_BATCHES_S[1])
    p1.write_snapshot(
        f"new-line/2026-12-02/w2/{file_stems[2]}.txt", slots[2], "w2-20261202"
    )

    p2 = ChainWriter(
        bundle_dir=bundle_dir,
        metric=NEW_METRIC,
        documentation="Waiting time of completed factory work orders (seconds).",
        station="new-line",
        buckets=NEW_BUCKETS_S,
        identity_at="2026-12-02T09:25:00Z",
        entries=entries,
    )
    p2.observe(W2_NEW_P2_OPENING_S)
    p2.write_snapshot(
        f"new-line/2026-12-02/w2/{file_stems[4]}.txt", slots[4], "w2-20261202"
    )
    p2.observe(W2_NEW_P2_BATCHES_S[0])
    p2.write_snapshot(
        f"new-line/2026-12-02/w2/{file_stems[5]}.txt", slots[5], "w2-20261202"
    )
    p2.observe(W2_NEW_P2_BATCHES_S[1])
    p2.write_snapshot(
        f"new-line/2026-12-02/w2/{file_stems[6]}.txt", slots[6], "w2-20261202"
    )

    write_bundle_manifest(
        bundle_dir,
        "b03-w2-break",
        "W2 下一排名时段：新站身份换程 + 一次抓取缺失",
        "新站 09:30 抓取缺失，进程在 09:20-09:40 之间以新身份重启；"
        "头尾累计桶仍递增但跨断点增长未获认证。旧站七拍完整同身份。",
        "2026-12-02T10:05:00Z",
        entries,
        extra={
            "cadence_seconds": 600,
            "schedule": {
                "slots": slots,
                "missing": [
                    {"station": "new-line", "slot": slots[3], "reason": "scrape_missing"}
                ],
                "identity_breaks": [
                    {"station": "new-line", "between": [slots[2], slots[4]],
                     "identity_from_at": "2026-12-02T09:00:00Z",
                     "identity_to_at": "2026-12-02T09:25:00Z"}
                ],
            },
        },
    )


def generate_b04(base: Path) -> None:
    bundle_dir = base / "b04-w3-single"
    entries: list[dict[str, Any]] = []
    chain = ChainWriter(
        bundle_dir=bundle_dir,
        metric=OLD_METRIC,
        documentation="Waiting time of completed factory work orders (milliseconds).",
        station="old-mill",
        buckets=OLD_BUCKETS_MS,
        identity_at="2026-12-03T08:30:00Z",
        entries=entries,
    )
    chain.write_snapshot(
        "old-mill/2026-12-03/w3/20261203T090000Z.txt",
        "2026-12-03T09:00:00Z", "w3-20261203",
    )
    chain.observe(W3_OLD_BATCHES_MS[0])
    chain.write_snapshot(
        "old-mill/2026-12-03/w3/20261203T093000Z.txt",
        "2026-12-03T09:30:00Z", "w3-20261203",
    )
    chain.observe(W3_OLD_BATCHES_MS[1])
    chain.write_snapshot(
        "old-mill/2026-12-03/w3/20261203T100000Z.txt",
        "2026-12-03T10:00:00Z", "w3-20261203",
    )
    write_bundle_manifest(
        bundle_dir,
        "b04-w3-single",
        "W3 补窗：仅旧站的单站观测窗（不跨站点）",
        "2026-12-03 的一个观测窗只有旧站抓取；用于验证只补单站窗时，"
        "未触及的 W1/W2 各站与日期沿用原报表口径。",
        "2026-12-03T10:05:00Z",
        entries,
        extra={"cadence_seconds": 1800, "cross_station": False},
    )


def generate_all(root: Path) -> list[Path]:
    base = bundles_root(root)
    if base.exists():
        shutil.rmtree(base)
    base.mkdir(parents=True, exist_ok=True)
    generate_b01(base)
    generate_b02(base)
    generate_b03(base)
    generate_b04(base)
    return sorted(path for path in base.rglob("*") if path.is_file())
