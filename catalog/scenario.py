"""Replay the audited catalog week end to end.

Timeline (week of 2026-12-07):

- Mon  full feed F1 (A, B)                       -> release R1 (workday, A formal 10)
- Fri  finance signs standalone correction C1    -> A weekend formal overridden to 8
- Sat  half-page feed H1, B missing (partial)    -> release R2, B retained, A shows 8
- Sat  full feed F2 confirmed full but absence
       revocation NOT authorized, B missing;
       supplier changes A weekend formal to 9    -> release R3, B retained, A still 8
- Sun  complete full feed F4 with explicit
       absence-revocation authorization, B absent-> release R4, B leaves
- Sun  correction C1 cancelled                   -> release R5, A weekend formal 9

Historical releases (including the weekend page showing 8 and its signed
basis) stay renderable and openable, and Monday's workday 10 is untouched.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

from catalog.core import (
    CatalogLedger,
    DayKind,
    FeedFile,
    FeedItem,
    FeedKind,
    PriceSet,
)
from catalog.render import parse_page, render_history, render_page

MON = date(2026, 12, 7)
FRI = date(2026, 12, 11)
SAT = date(2026, 12, 12)
SUN = date(2026, 12, 13)

WORKDAY = DayKind.WORKDAY
WEEKEND = DayKind.WEEKEND


@dataclass(frozen=True)
class ScenarioHandles:
    ledger: CatalogLedger
    releases: dict[str, object]
    correction_id: str


def build_ledger() -> ScenarioHandles:
    ledger = CatalogLedger()
    releases: dict[str, object] = {}

    # Monday: full-page catalog resumes after the earlier incremental feeds.
    ledger.ingest(
        FeedFile(
            feed_id="F1",
            kind=FeedKind.FULL,
            received_on=MON,
            items=[
                FeedItem(
                    "A",
                    {
                        WORKDAY: PriceSet(Decimal("10"), Decimal("10.5")),
                        WEEKEND: PriceSet(Decimal("8.5"), Decimal("9.5")),
                    },
                ),
                FeedItem(
                    "B",
                    {
                        WORKDAY: PriceSet(Decimal("20"), Decimal("20.5")),
                        WEEKEND: PriceSet(Decimal("18"), Decimal("18.5")),
                    },
                ),
            ],
            note="full-page catalog resumed",
        )
    )
    releases["R1"] = ledger.publish("R1", MON, WORKDAY)

    # Finance signs a standalone weekend correction for A.
    correction = ledger.sign_correction(
        correction_id="C1",
        code="A",
        day_kind=WEEKEND,
        price=Decimal("8"),
        signed_on=FRI,
        basis="周末人工订正：财务单独签批的周末结算价 8",
    )

    # Half-page directory arrives with only half the items; B is missing.
    ledger.ingest(
        FeedFile(
            feed_id="H1",
            kind=FeedKind.HALF_PAGE,
            received_on=SAT,
            items=[
                FeedItem("A", {WEEKEND: PriceSet(Decimal("8.5"), Decimal("9.5"))}),
            ],
            note="half page, B omitted",
        )
    )
    releases["R2"] = ledger.publish("R2", SAT, WEEKEND)

    # Confirmed full-volume feed, but no absence-revocation authorization;
    # supplier overwrites the weekend formal column with 9. B still missing.
    ledger.ingest(
        FeedFile(
            feed_id="F2",
            kind=FeedKind.FULL,
            received_on=SAT,
            items=[
                FeedItem("A", {WEEKEND: PriceSet(Decimal("9"), Decimal("9.5"))}),
            ],
            authorize_absence_revocation=False,
            note="full volume, revocation not authorized, B omitted",
        )
    )
    releases["R3"] = ledger.publish("R3", SAT, WEEKEND)

    # Explicitly authorized complete full directory finally arrives.
    ledger.ingest(
        FeedFile(
            feed_id="F4",
            kind=FeedKind.FULL,
            received_on=SUN,
            items=[
                FeedItem("A", {WEEKEND: PriceSet(Decimal("9"), Decimal("9.5"))}),
            ],
            authorize_absence_revocation=True,
            note="complete full directory, absence revocation authorized",
        )
    )
    releases["R4"] = ledger.publish("R4", SUN, WEEKEND)

    # Manual correction is cancelled; the feed's formal 9 now shows.
    ledger.cancel_correction("C1", SUN)
    releases["R5"] = ledger.publish("R5", SUN, WEEKEND)

    return ScenarioHandles(ledger=ledger, releases=releases, correction_id=correction.correction_id)


def write_pages(out_dir: Path) -> ScenarioHandles:
    handles = build_ledger()
    out_dir.mkdir(parents=True, exist_ok=True)
    for release_id, publication in handles.releases.items():
        (out_dir / f"release-{release_id}.html").write_text(
            render_page(publication), encoding="utf-8"
        )
    (out_dir / "index.html").write_text(
        render_history(handles.ledger.publications), encoding="utf-8"
    )
    return handles


def summary() -> str:
    handles = build_ledger()
    lines = ["发布核对摘要", "=" * 40]
    for release_id, publication in handles.releases.items():
        parsed = parse_page(render_page(publication))
        row_a = parsed["rows"].get("A")
        b_state = "B在" if "B" in parsed["codes"] else "B已离开"
        if row_a is not None:
            correction = row_a["correction"] or "-"
            lines.append(
                f"{release_id} {publication.on_date} {publication.day_kind.value}: "
                f"A 正式价={row_a['formal']} 试算价={row_a['trial']} "
                f"采用栏={row_a['adopted_column']} 订正={correction} | {b_state}"
            )
        else:
            lines.append(f"{release_id}: A 缺席 | {b_state}")
    lines.append("")
    lines.append(f"B 实际离开的发布: {handles.ledger.release_where_left('B')}")
    return "\n".join(lines)


if __name__ == "__main__":
    pages_dir = Path(__file__).resolve().parent.parent / "catalog_pages"
    write_pages(pages_dir)
    print(summary())
    print(f"\n页面已写入: {pages_dir}")
