"""Reference-time and day-partition pipeline.

Samples arrive as ``[device, boot, counter, value]`` rows in an append-only
MessagePack store.  A device reports the same local counters again after a
reboot, so the true boot segment is ``(device, boot)`` and each segment is
calibrated independently.  Calibration orders arrive as
``[device, boot, counter, utc_ms, revision]`` rows in a second store.

The pipeline computes one reference timestamp per sample from its true boot
segment, its sample counter and the highest provable revision, then assigns
every sample to its real UTC day — rows that genuinely cross UTC midnight
land in the new day, never dragged back into the old one.

Ingestion is idempotent: resubmitted orders or source rows are exact
duplicates of already-seen content and produce no new result.  A local
calibration change only re-resolves the affected segments, re-reads only the
affected sample rows from the store, and republishes only the affected day
partitions, each as one complete atomic version.
"""

from __future__ import annotations

from array import array
from dataclasses import dataclass, field

from .publish import Publisher, day_of
from .resolve import Anchor, Resolution, resolve
from .store import RowStore

UNRESOLVED = -1


@dataclass
class Segment:
    id: int
    device: str
    boot: int
    rows: array = field(default_factory=lambda: array("i"))  # store row numbers
    counters: array = field(default_factory=lambda: array("q"))
    anchors: list[Anchor] = field(default_factory=list)
    resolution: Resolution | None = None

    @property
    def key(self) -> tuple:
        return (self.device, self.boot)


class Pipeline:
    def __init__(
        self,
        sample_store: RowStore,
        anchor_store: RowStore,
        publisher: Publisher,
        tick_ms: int = 1000,
    ):
        self.samples = sample_store
        self.anchors = anchor_store
        self.publisher = publisher
        self.tick_ms = tick_ms
        self.segments: list[Segment] = []
        self.seg_by_key: dict[tuple, int] = {}
        self.sample_seg = array("i")
        self.sample_utc = array("q")
        self.sample_day = array("i")
        self.day_index: dict[int, set[int]] = {}
        self.seen_samples: set[tuple] = set()
        self.seen_anchors: set[tuple] = set()
        self._anchor_seq = 0
        self.publications: list[dict] = []

    # ------------------------------------------------------------------ state

    def _segment_for(self, device: str, boot: int) -> Segment:
        key = (device, boot)
        seg_id = self.seg_by_key.get(key)
        if seg_id is None:
            seg_id = len(self.segments)
            self.seg_by_key[key] = seg_id
            self.segments.append(Segment(id=seg_id, device=device, boot=boot))
        return self.segments[seg_id]

    def _time_of(self, seg: Segment, counter: int) -> int:
        if seg.resolution is None:
            return UNRESOLVED
        return seg.resolution.time_at(counter, self.tick_ms)

    # ----------------------------------------------------------------- ingest

    def _register_sample(self, row_no: int, row: list) -> bool:
        device, boot, counter, value = row
        identity = (device, boot, counter)
        if identity in self.seen_samples:
            return False
        self.seen_samples.add(identity)
        seg = self._segment_for(device, boot)
        seg.rows.append(row_no)
        seg.counters.append(counter)
        utc = self._time_of(seg, counter)
        day = day_of(utc) if utc != UNRESOLVED else UNRESOLVED
        self.sample_seg.append(seg.id)
        self.sample_utc.append(utc)
        self.sample_day.append(day)
        if day != UNRESOLVED:
            self.day_index.setdefault(day, set()).add(row_no)
        return True

    def _register_anchor(self, row: list) -> Segment | None:
        device, boot, counter, utc_ms, revision = row
        anchor = Anchor(device, boot, counter, utc_ms, revision, seq=self._anchor_seq)
        if anchor.key in self.seen_anchors:
            return None
        self._anchor_seq += 1
        self.seen_anchors.add(anchor.key)
        seg = self._segment_for(device, boot)
        seg.anchors.append(anchor)
        return seg

    def _resolve_segment(self, seg: Segment) -> set[int] | None:
        """Re-resolve one segment; affected days (old and new) iff anything moved."""
        new = resolve(seg.anchors, self.tick_ms)
        old = seg.resolution
        if (
            old is not None
            and new is not None
            and old.base_ms == new.base_ms
            and old.revision == new.revision
            and old.disputed == new.disputed
        ):
            return None
        seg.resolution = new
        affected: set[int] = set()
        for pos, row_no in enumerate(seg.rows):
            utc = self._time_of(seg, seg.counters[pos])
            if utc == self.sample_utc[row_no]:
                continue
            old_day = self.sample_day[row_no]
            new_day = day_of(utc) if utc != UNRESOLVED else UNRESOLVED
            self.sample_utc[row_no] = utc
            self.sample_day[row_no] = new_day
            if old_day != UNRESOLVED:
                self.day_index[old_day].discard(row_no)
                affected.add(old_day)
            if new_day != UNRESOLVED:
                self.day_index.setdefault(new_day, set()).add(row_no)
                affected.add(new_day)
        return affected

    # ---------------------------------------------------------------- publish

    def _day_payload(self, day: int, rows: list[list]) -> dict:
        entries = []
        calibration = {}
        for row_no, row in rows:
            device, boot, counter, value = row
            utc = self.sample_utc[row_no]
            entries.append([device, boot, counter, utc, value])
            seg = self.segments[self.sample_seg[row_no]]
            if seg.resolution is not None:
                calibration[f"{device}|{boot}"] = {
                    "revision": seg.resolution.revision,
                    "disputed": seg.resolution.disputed,
                }
        entries.sort(key=lambda e: (e[3], e[0], e[1], e[2]))
        return {"day": day, "rows": entries, "calibration": calibration}

    def _publish(self, kind: str, days: set[int], prefetched: dict | None = None) -> None:
        published = {}
        for day in sorted(days):
            row_nos = sorted(self.day_index.get(day, ()))
            if not row_nos and str(day) not in self.publisher.manifest:
                continue  # never-published empty day: nothing to retract
            if prefetched is not None:
                rows = [(rn, prefetched[rn]) for rn in row_nos]
            else:
                rows = zip(row_nos, self.samples.read_rows_at(row_nos))
            payload = self._day_payload(day, list(rows))
            record = self.publisher.publish_day_if_changed(day, payload)
            if record is not None:
                published[day] = record.version
        if published:
            self.publications.append(
                {"seq": len(self.publications) + 1, "kind": kind, "days": published}
            )

    # ------------------------------------------------------------------- API

    def full_recompute(self) -> None:
        """Rebuild all reference times and republish every day from scratch."""
        self.segments.clear()
        self.seg_by_key.clear()
        self.sample_seg = array("i")
        self.sample_utc = array("q")
        self.sample_day = array("i")
        self.day_index.clear()
        self.seen_samples.clear()
        self.seen_anchors.clear()
        self._anchor_seq = 0
        prefetched = {}
        for row_no, row in self.samples.iter_rows():
            if self._register_sample(row_no, row):
                prefetched[row_no] = row
        touched = set()
        for _, row in self.anchors.iter_rows():
            seg = self._register_anchor(row)
            if seg is not None:
                touched.add(seg.id)
        for seg_id in sorted(touched):
            self._resolve_segment(self.segments[seg_id])
        self._publish("full", set(self.day_index), prefetched=prefetched)

    def submit_samples(self, rows: list[list]) -> None:
        """Append source rows; resubmitted duplicates yield no new result."""
        changed_days = set()
        for row in rows:
            identity = tuple(row[:3])
            if identity in self.seen_samples:
                continue
            row_no = self.samples.append(row)
            self._register_sample(row_no, row)
            day = self.sample_day[row_no]
            if day != UNRESOLVED:
                changed_days.add(day)
        self._publish("samples", changed_days)

    def submit_anchors(self, rows: list[list]) -> None:
        """Append calibration orders; only genuinely affected days republish."""
        touched: dict[int, Segment] = {}
        for row in rows:
            key = tuple(row)
            if key in self.seen_anchors:
                continue
            self.anchors.append(row)
            seg = self._register_anchor(row)
            if seg is not None:
                touched[seg.id] = seg
        affected_days: set[int] = set()
        for seg_id in sorted(touched):
            moved = self._resolve_segment(touched[seg_id])
            if moved:
                affected_days |= moved
        self._publish("anchors", affected_days)


def legacy_whole_day_assign(counters: list[int], anchors: list[Anchor], tick_ms: int) -> list[int]:
    """The old, buggy behavior: recompute the whole segment's day from the
    last-arrived anchor, dragging rows that truly crossed UTC midnight back
    into the anchor's day.  Kept only to document and test the fix."""
    last = max(anchors, key=lambda a: a.seq)
    day = day_of(last.utc_ms)
    return [day for _ in counters]
