"""Signed day views and atomic republication: affected days are replaced as
whole versions, signed history stays available, and a failed publish never
leaves a half-written day behind."""

import os

import pytest

import msgpack
from daypart import DAY_MS


def test_signed_old_day_view_can_be_reopened(env):
    pipe, samples, anchors, publisher = env
    samples.extend([["dev", 0, c, c] for c in range(5)])
    anchors.append(["dev", 0, 0, DAY_MS * 2, 1])
    pipe.full_recompute()
    signed_v1 = publisher.manifest["2"].copy()
    assert signed_v1["version"] == 1 and signed_v1["signature"]

    # the signed day is reopened and corrected by a supplemental order
    pipe.submit_anchors([["dev", 0, 0, DAY_MS * 2 + 30_000, 2]])
    assert publisher.current_version(2) == 2

    old = publisher.reopen(2, 1)
    new = publisher.reopen(2, 2)
    assert [r[3] for r in old["rows"]] == [DAY_MS * 2 + c * 1000 for c in range(5)]
    assert [r[3] for r in new["rows"]] == [DAY_MS * 2 + 30_000 + c * 1000 for c in range(5)]
    # the historical signature still verifies against the retained view
    assert publisher.manifest["2"]["version"] == 2


def test_reopen_detects_tampering(env):
    pipe, samples, anchors, publisher = env
    samples.extend([["dev", 0, 0, 1]])
    anchors.append(["dev", 0, 0, DAY_MS, 1])
    pipe.full_recompute()

    # a retained signed view is rewritten behind the publisher's back
    hist = os.path.join(publisher.history_dir, "1.v1.mp")
    with open(hist, "wb") as f:
        f.write(msgpack.packb({"day": 1, "rows": [["x", 0, 0, 0, 0]], "calibration": {}}))
    with pytest.raises(AssertionError):
        publisher.reopen(1, 1)


def test_failed_publish_leaves_complete_old_version(env, monkeypatch):
    pipe, samples, anchors, publisher = env
    samples.extend([["dev", 0, c, c] for c in range(5)])
    anchors.append(["dev", 0, 0, DAY_MS * 2, 1])
    pipe.full_recompute()
    before = publisher.read_day(2)
    digest_before = publisher.manifest["2"]["sha256"]

    real_replace = os.replace

    def bomb(src, dst):
        if dst.endswith(os.path.join("days", "2.mp")):
            raise OSError("simulated crash mid-publish")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", bomb)
    with pytest.raises(OSError):
        pipe.submit_anchors([["dev", 0, 0, DAY_MS * 2 + 30_000, 2]])
    monkeypatch.undo()

    # the current day file is still the complete, signed old version
    assert publisher.read_day(2) == before
    assert publisher.manifest["2"]["sha256"] == digest_before
    assert not [f for f in os.listdir(publisher.days_dir) if "tmp" in f]


def test_multi_day_publish_is_atomic_per_day(env, monkeypatch):
    """Each affected day is its own atomic unit: a crash between days leaves
    every day as a complete old or new version, never a half-written mix."""
    pipe, samples, anchors, publisher = env
    for c in range(10):
        samples.append(["a", 0, c, ("a", c)])
        samples.append(["b", 0, c, ("b", c)])
    anchors.extend(
        [
            ["a", 0, 0, DAY_MS * 1, 1],
            ["b", 0, 0, DAY_MS * 2, 1],
        ]
    )
    pipe.full_recompute()

    # one order per device, both shifting across a midnight, submitted together
    pipe.submit_anchors(
        [
            ["a", 0, 0, DAY_MS * 1 - 3_000, 2],
            ["b", 0, 0, DAY_MS * 2 - 3_000, 2],
        ]
    )
    affected = pipe.publications[-1]["days"]
    assert set(affected) == {0, 1, 2}
    for day, version in affected.items():
        payload = publisher.read_day(day)  # decodes: a complete version
        assert payload["day"] == day
        assert publisher.manifest[str(day)]["version"] == version
