"""Rows that truly cross UTC midnight belong to the new day.  The old batch
recomputed the whole segment's day from the last-arrived anchor and dragged
those rows back into the old day; the pipeline must not."""

from daypart import DAY_MS, day_of, legacy_whole_day_assign

from .conftest import rows_of


def test_rows_crossing_midnight_land_in_their_true_day(env):
    pipe, samples, anchors, publisher = env
    # counters 0..9, one sample per second; counter 5 sits exactly at midnight
    samples.extend([["dev", 0, c, c] for c in range(10)])
    anchors.append(["dev", 0, 5, DAY_MS, 1])
    pipe.full_recompute()

    assert [r[2] for r in rows_of(publisher, 0)] == [0, 1, 2, 3, 4]
    assert [r[2] for r in rows_of(publisher, 1)] == [5, 6, 7, 8, 9]


def test_legacy_whole_day_recompute_misfiles_cross_midnight_rows(env):
    pipe, samples, anchors, publisher = env
    samples.extend([["dev", 0, c, c] for c in range(10)])
    anchors.append(["dev", 0, 5, DAY_MS, 1])
    pipe.full_recompute()

    seg = pipe.segments[0]
    legacy_days = legacy_whole_day_assign(list(seg.counters), seg.anchors, pipe.tick_ms)
    # the old behavior puts every row in the anchor's day...
    assert legacy_days == [1] * 10
    # ...while the truth splits the segment across the midnight boundary
    true_days = [day_of(pipe.sample_utc[rn]) for rn in seg.rows]
    assert true_days == [0] * 5 + [1] * 5


def test_late_anchor_still_splits_days_per_sample(env):
    """A supplemental order covering only a few samples recalibrates the whole
    segment, and rows still land per-sample on their true day."""
    pipe, samples, anchors, publisher = env
    samples.extend([["dev", 0, c, c] for c in range(10)])
    anchors.append(["dev", 0, 5, DAY_MS, 1])
    pipe.full_recompute()
    # supplemental order: one sample, one new revision, shifts the segment +2 s
    pipe.submit_anchors([["dev", 0, 7, DAY_MS + 4_000, 2]])

    assert [r[2] for r in rows_of(publisher, 0)] == [0, 1, 2]
    assert [r[2] for r in rows_of(publisher, 1)] == [3, 4, 5, 6, 7, 8, 9]
    # exactly two publications: the initial full one and the incremental one
    assert [p["kind"] for p in pipe.publications] == ["full", "anchors"]
    assert pipe.publications[1]["days"] == {0: 2, 1: 2}
