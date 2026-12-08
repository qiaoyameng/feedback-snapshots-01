"""Idempotent ingestion: interleaved resubmission of supplemental orders and
source rows produces only the one genuine new result."""

from daypart import DAY_MS

from .conftest import rows_of


def test_interleaved_resubmission_yields_no_extra_publication(env):
    pipe, samples, anchors, publisher = env
    sample_rows = [["dev", 0, c, c] for c in range(8)]
    anchor_rows = [["dev", 0, 0, DAY_MS * 2, 1]]
    samples.extend(sample_rows)
    anchors.extend(anchor_rows)
    pipe.full_recompute()
    assert len(pipe.publications) == 1

    # one genuine new order, interleaved with resubmitted orders and rows
    pipe.submit_anchors(anchor_rows)  # exact resubmission: no-op
    pipe.submit_samples(sample_rows)  # exact resubmission: no-op
    assert len(pipe.publications) == 1

    pipe.submit_anchors(anchor_rows + [["dev", 0, 0, DAY_MS * 2 + 60_000, 2]])
    pipe.submit_samples(sample_rows)  # still duplicates
    pipe.submit_anchors(anchor_rows)  # still duplicates
    # exactly one new publication, from the one genuinely new order
    assert len(pipe.publications) == 2
    assert pipe.publications[1]["kind"] == "anchors"
    assert pipe.publications[1]["days"] == {2: 2}
    assert [r[3] for r in rows_of(publisher, 2)] == [
        DAY_MS * 2 + 60_000 + c * 1000 for c in range(8)
    ]
    # the duplicate rows were never appended to the stores
    assert len(samples) == 8
    assert len(anchors) == 2


def test_identical_recalibration_republishes_nothing(env):
    pipe, samples, anchors, publisher = env
    samples.extend([["dev", 0, c, c] for c in range(4)])
    anchors.append(["dev", 0, 0, DAY_MS * 3, 1])
    pipe.full_recompute()
    v1 = publisher.current_version(3)

    # a different order that implies the very same calibration
    pipe.submit_anchors([["dev", 0, 2, DAY_MS * 3 + 2_000, 1]])
    assert publisher.current_version(3) == v1
    assert len(pipe.publications) == 1
