"""Safety-gated coalescing decision for consecutive SQLite rebuilds.

The planner never merges purely by text matching.  For every adjacent pair of
batch-rebuild steps it compares the *observed* intermediate snapshot ``S1``
(after the first step) with the snapshot ``S2`` after the second step across the
full delivery surface: catalog columns/defaults/constraints/indexes, row
checksums and fingerprints, canonical query results, and independent-connection
write probes (success, failure class/message and observed default reads).

A boundary is mergeable only when collapsing the checkpoint removes no
observable transition.  When a probe or query differs -- for example a write
that fails under the intermediate CHECK but succeeds after the constraint
phase -- the boundary is retained verbatim.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from .observe import Snapshot
from .observe import compare_snapshots


@dataclass
class BoundaryDecision:
    boundary: str
    merge: bool
    reason: str
    changed_dimensions: list[str]
    evidence: dict

    def to_dict(self) -> dict:
        return {
            "boundary": self.boundary,
            "merge": self.merge,
            "reason": self.reason,
            "changed_dimensions": self.changed_dimensions,
            "evidence": self.evidence,
        }


def decide_boundary(
    after_first: Snapshot,
    after_second: Snapshot,
    *,
    boundary: str = "step_pair",
) -> BoundaryDecision:
    """Decide whether the checkpoint between two consecutive rebuilds is inert.

    ``after_first`` is the state at the intermediate transition that a merge
    would remove; ``after_second`` is the endpoint the merged rebuild reaches.
    """

    diff = compare_snapshots(after_first, after_second)
    changed = [d.dimension for d in diff.changed]

    # Raw default spelling is allowed to differ: semantically normalised
    # defaults and behavioural default probes are the contract.
    benign_spelling_only = changed == ["defaults_normalized"] and (
        after_first.defaults_normalized == after_second.defaults_normalized
    )

    if not diff.equal and not benign_spelling_only:
        probe_evidence: dict = {}
        probe_dim = next(
            (d for d in diff.dimensions if d.dimension == "write_probes"), None
        )
        if probe_dim is not None and not probe_dim.equal:
            probe_evidence = probe_dim.detail.get("probes", {})
        reason_parts = [
            f"intermediate state differs on: {', '.join(changed)}"
        ]
        if "write_probes" in changed:
            divergent = [
                name
                for name, pair in probe_evidence.items()
                if pair.get("a") != pair.get("b")
            ]
            if divergent:
                reason_parts.append(
                    "independent write trials change outcome at the boundary: "
                    + ", ".join(divergent)
                )
        return BoundaryDecision(
            boundary=boundary,
            merge=False,
            reason="; ".join(reason_parts),
            changed_dimensions=changed,
            evidence=diff.to_dict(),
        )

    note = "all observable dimensions identical"
    if benign_spelling_only:
        note = (
            "only raw DEFAULT spelling differs "
            f"({after_first.defaults_normalized.get(_only_default(after_first))!r} "
            "normalised); effective defaults and write behaviour match"
        )
    return BoundaryDecision(
        boundary=boundary,
        merge=True,
        reason=f"intermediate checkpoint is observationally inert ({note})",
        changed_dimensions=[],
        evidence=diff.to_dict(),
    )


def _only_default(snapshot: Snapshot) -> str:
    for name, value in snapshot.defaults_normalized.items():
        if value is not None:
            return name
    return next(iter(snapshot.defaults_normalized), "")


def plan_groups(
    step_count: int,
    decisions: Sequence[BoundaryDecision],
) -> list[list[int]]:
    """Greedy grouping of step indices into coalesced revision groups.

    ``decisions[k]`` decides the boundary between step ``k`` and step ``k+1``
    (the comparison of the checkpoints after those steps).  A ``merge=True``
    decision joins the two steps into one batch rebuild group.
    """

    if step_count == 0:
        return []
    groups: list[list[int]] = [[0]]
    for k, decision in enumerate(decisions):
        if k >= step_count - 1:
            break
        if decision.merge:
            groups[-1].append(k + 1)
        else:
            groups.append([k + 1])
    return groups
