"""True boot segments: a device reports the same local counters before and
after a reboot; each calibration segment is valid for its own boot only."""

from daypart import DAY_MS

from .conftest import rows_of


def test_same_counters_two_boots_calibrated_independently(env):
    pipe, samples, anchors, publisher = env
    # boot 0 and boot 1 report identical local counters 0..4
    samples.extend([["dev", 0, c, f"b0-{c}"] for c in range(5)])
    samples.extend([["dev", 1, c, f"b1-{c}"] for c in range(5)])
    anchors.extend(
        [
            ["dev", 0, 0, DAY_MS + 10_000, 1],  # boot 0: day 1 + 10 s
            ["dev", 1, 0, DAY_MS * 3 + 50_000, 1],  # boot 1: day 3 + 50 s
        ]
    )
    pipe.full_recompute()

    day1 = rows_of(publisher, 1)
    day3 = rows_of(publisher, 3)
    assert [r[4] for r in day1] == [f"b0-{c}" for c in range(5)]
    assert [r[4] for r in day3] == [f"b1-{c}" for c in range(5)]
    # identical local counter, different true reference time per boot segment
    assert day1[0][3] == DAY_MS + 10_000
    assert day3[0][3] == DAY_MS * 3 + 50_000


def test_reference_time_from_segment_counter_and_revision(env):
    pipe, samples, anchors, publisher = env
    samples.extend([["dev", 0, c, c] for c in range(10)])
    anchors.extend(
        [
            ["dev", 0, 0, DAY_MS * 5, 1],  # rev 1: counter 0 at midnight day 5
            ["dev", 0, 0, DAY_MS * 5 + 60_000, 2],  # rev 2 supersedes
        ]
    )
    pipe.full_recompute()
    rows = rows_of(publisher, 5)
    # highest provable revision (2) wins; sample counter offsets from the anchor
    assert [r[3] for r in rows] == [DAY_MS * 5 + 60_000 + c * 1000 for c in range(10)]
    assert publisher.read_day(5)["calibration"]["dev|0"]["revision"] == 2
