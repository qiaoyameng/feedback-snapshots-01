"""Calibration-order (anchor) resolution for one boot segment.

A calibration order maps one local counter of one boot segment of one device
to a UTC instant, and carries a revision number.  All orders of the same
revision must agree on a single implied base (``utc_ms - counter * tick_ms``);
if they do not, the revision is *disputed* and cannot be proven.

The effective calibration for a segment is the highest provable revision.
A disputed revision can never shift samples whose reference time is already
determined by a provable revision of the same segment.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Anchor:
    device: str
    boot: int
    counter: int
    utc_ms: int
    revision: int
    seq: int  # arrival order of the order itself

    @property
    def key(self) -> tuple:
        """Identity used to deduplicate resubmitted orders."""
        return (self.device, self.boot, self.counter, self.utc_ms, self.revision)


@dataclass
class Resolution:
    base_ms: int  # utc_ms at counter 0
    revision: int
    disputed: bool
    anchors: list[Anchor] = field(default_factory=list)

    def time_at(self, counter: int, tick_ms: int) -> int:
        return self.base_ms + counter * tick_ms


def resolve(anchors: list[Anchor], tick_ms: int) -> Resolution | None:
    """Resolve the effective calibration for one segment.

    Returns None when the segment has no orders at all.  The highest provable
    revision wins; a revision is provable iff every order carrying it implies
    the same base.  If no revision is provable, fall back to the earliest
    arrived order of the highest (disputed) revision and flag the result.
    """
    if not anchors:
        return None
    by_revision: dict[int, list[Anchor]] = {}
    for anchor in anchors:
        by_revision.setdefault(anchor.revision, []).append(anchor)

    provable: dict[int, int] = {}
    for revision, group in by_revision.items():
        bases = {a.utc_ms - a.counter * tick_ms for a in group}
        if len(bases) == 1:
            provable[revision] = bases.pop()

    if provable:
        revision = max(provable)
        return Resolution(
            base_ms=provable[revision],
            revision=revision,
            disputed=False,
            anchors=list(by_revision[revision]),
        )

    revision = max(by_revision)
    first = min(by_revision[revision], key=lambda a: a.seq)
    return Resolution(
        base_ms=first.utc_ms - first.counter * tick_ms,
        revision=revision,
        disputed=True,
        anchors=[first],
    )
