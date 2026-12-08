"""Disputes: same revision, different anchors.  A disputed revision is not
provable and can never override samples whose reference time is already
determined by a provable revision of the same segment."""

from daypart import DAY_MS, resolve

from .conftest import rows_of


def test_disputed_revision_cannot_override_provable_neighbors(env):
    pipe, samples, anchors, publisher = env
    samples.extend([["dev", 0, c, c] for c in range(6)])
    anchors.append(["dev", 0, 0, DAY_MS * 2 + 1_000, 1])  # provable rev 1
    pipe.full_recompute()
    before = [r[3] for r in rows_of(publisher, 2)]

    # two conflicting orders arrive carrying the same revision 2
    pipe.submit_anchors(
        [
            ["dev", 0, 0, DAY_MS * 7 + 5_000, 2],
            ["dev", 0, 0, DAY_MS * 9 + 5_000, 2],
        ]
    )
    # nothing moves: the dispute is not provable, rev 1 still governs
    assert [r[3] for r in rows_of(publisher, 2)] == before
    assert pipe.publications[-1]["kind"] == "full"  # no new publication at all
    seg = pipe.segments[0]
    assert seg.resolution.revision == 1
    assert not seg.resolution.disputed


def test_higher_provable_revision_settles_dispute(env):
    pipe, samples, anchors, publisher = env
    samples.extend([["dev", 0, c, c] for c in range(6)])
    anchors.extend(
        [
            ["dev", 0, 0, DAY_MS * 2 + 1_000, 1],
            ["dev", 0, 0, DAY_MS * 7, 2],
            ["dev", 0, 0, DAY_MS * 9, 2],  # rev 2 disputed
        ]
    )
    pipe.full_recompute()
    assert pipe.segments[0].resolution.revision == 1

    # a single consistent revision 3 resolves the dispute
    pipe.submit_anchors([["dev", 0, 0, DAY_MS * 4 + 2_000, 3]])
    rows = rows_of(publisher, 4)
    assert [r[3] for r in rows] == [DAY_MS * 4 + 2_000 + c * 1000 for c in range(6)]
    assert pipe.segments[0].resolution.revision == 3


def test_segment_with_only_disputed_orders_falls_back_deterministically(env):
    pipe, samples, anchors, publisher = env
    samples.extend([["dev", 0, c, c] for c in range(3)])
    anchors.extend(
        [
            ["dev", 0, 0, DAY_MS * 8, 1],  # arrived first -> fallback winner
            ["dev", 0, 0, DAY_MS * 6, 1],
        ]
    )
    pipe.full_recompute()
    seg = pipe.segments[0]
    assert seg.resolution.disputed
    assert [r[3] for r in rows_of(publisher, 8)] == [DAY_MS * 8 + c * 1000 for c in range(3)]
    assert publisher.read_day(8)["calibration"]["dev|0"]["disputed"] is True


def test_resolve_unit_levels():
    from daypart import Anchor

    provable = [Anchor("d", 0, 0, 10_000, 1, 0), Anchor("d", 0, 5, 15_000, 1, 1)]
    res = resolve(provable, tick_ms=1000)
    assert res.base_ms == 10_000 and res.revision == 1 and not res.disputed

    disputed = provable + [Anchor("d", 0, 0, 99_000, 2, 2), Anchor("d", 0, 0, 88_000, 2, 3)]
    res = resolve(disputed, tick_ms=1000)
    assert res.revision == 1  # highest provable revision wins
