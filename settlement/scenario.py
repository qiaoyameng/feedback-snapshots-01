"""Reference replay of the north/south settlement incident.

The scenario is deliberately data-driven: each publish boundary is explicit so
the three published totals (12, 5, 8) can be checked independently of the
final state.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List

from .ledger import Ledger, SimulatedCrash, SourceEvent


@dataclass(frozen=True)
class ScenarioStep:
    label: str
    events: tuple
    publish: bool = True


def reference_steps() -> List[ScenarioStep]:
    """The reconciliation stream in source order.

    Publication boundaries correspond to the three issued daily reports:
    initial north+south (12), north manifest retraction (5), south correction
    (8).  Evidence-only events after that are ingested without publishing, so
    they remain auditable without inventing extra cosmetic closes.
    """
    north_initial = SourceEvent(
        source_region="north",
        source_position=1,
        source_revision=1,
        kind="balance",
        business_day=5,
        account="A",
        quantity=7,
    )
    south_initial = SourceEvent(
        source_region="south",
        source_position=1,
        source_revision=9,
        kind="balance",
        business_day=28,
        account="B",
        quantity=5,
    )
    north_manifest = SourceEvent(
        source_region="north",
        source_position=2,
        source_revision=2,
        kind="manifest",
        business_day=5,
        covered_accounts=(),
    )
    south_correction = SourceEvent(
        source_region="south",
        source_position=2,
        source_revision=10,
        kind="balance",
        business_day=9,
        account="B",
        quantity=8,
    )
    south_manifest = SourceEvent(
        source_region="south",
        source_position=3,
        source_revision=11,
        kind="manifest",
        business_day=28,
        covered_accounts=("B",),
    )
    north_misowned_withdrawal = SourceEvent(
        source_region="north",
        source_position=3,
        source_revision=3,
        kind="withdrawal",
        business_day=28,
        account="B",
        quantity=8,
        issued_region="north",
        ticket_ref="N-WD-001",
    )
    south_stale_correction = SourceEvent(
        source_region="south",
        source_position=4,
        source_revision=9,
        kind="balance",
        business_day=9,
        account="B",
        quantity=5,
    )
    south_authorized_withdrawal = SourceEvent(
        source_region="south",
        source_position=5,
        source_revision=12,
        kind="withdrawal",
        business_day=9,
        account="B",
        quantity=8,
        issued_region="south",
        ticket_ref="S-WD-001",
    )
    south_early_resend = SourceEvent(
        source_region="south",
        source_position=6,
        source_revision=9,
        kind="balance",
        business_day=9,
        account="B",
        quantity=5,
    )
    return [
        ScenarioStep(
            "initial north A=7 and south B=5",
            (north_initial, south_initial),
        ),
        ScenarioStep(
            "north complete manifest covers A's scope and proves A absent",
            (north_manifest,),
        ),
        ScenarioStep(
            "south revision 10 corrects B to 8 on business day 9",
            (south_correction,),
        ),
        ScenarioStep(
            "south complete manifest repeats B=8",
            (south_manifest,),
            publish=False,
        ),
        ScenarioStep(
            "north-issued withdrawal miswrites south B",
            (north_misowned_withdrawal,),
            publish=False,
        ),
        ScenarioStep(
            "late stale revision 9 cannot resurrect B=5",
            (south_stale_correction,),
            publish=False,
        ),
        ScenarioStep(
            "south-authorized withdrawal removes B",
            (south_authorized_withdrawal,),
        ),
        ScenarioStep(
            "earlier B=5 resend cannot change the final result",
            (south_early_resend,),
            publish=False,
        ),
    ]


def build_reference_ledger(path: Any = ":memory:") -> Ledger:
    """Replay the full incident, publishing at each boundary."""
    ledger = Ledger(path)
    for step in reference_steps():
        for event in step.events:
            ledger.ingest(event)
        if step.publish:
            ledger.publish()
    return ledger


def build_crash_recovery_ledger(path: Any) -> Dict[str, Any]:
    """Model a stop after the B correction is posted.

    The correction is durable, its source position is not yet confirmed, and no
    close exists for it.  Recovery must publish exactly one new close and leave
    the confirmed cursor at the correction's position.
    """
    ledger = Ledger(path)
    steps = reference_steps()
    for step in steps[:2]:
        for event in step.events:
            ledger.ingest(event)
        ledger.publish()
    correction = steps[2].events[0]
    try:
        ledger.ingest(correction, fail_after_post=True)
    except SimulatedCrash:
        pass
    # The EVENT is committed; only the progress acknowledgement is lost.
    ledger.disconnect()

    recovered = Ledger(path)
    before = len(recovered.closes())
    report = recovered.publish()
    after = len(recovered.closes())
    receipt = recovered.receipt()
    return {
        "ledger": recovered,
        "before_closes": before,
        "after_closes": after,
        "report": report,
        "receipt": receipt,
    }
