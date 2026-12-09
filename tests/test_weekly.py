"""Tests for the weekly case settlement pages and allocator.

The critical properties: every real case is filed once even when it arrives
from several sources, a case held by one group spends one seat and one unit of
budget, the page publishes the fullest allocation then the one closest to the
ideal shares, a late responsibility vote only changes the new version, and
re-signing after claims leaves earlier versions and their evidence readable.
"""

import csv
import io
from fractions import Fraction

import pytest
import pytest_asyncio

from datasette.app import Datasette
from datasette.weekly import Case, Group, allocate, report_csv, file_case, upsert_batch

GROUPS = [
    {"grp": 1, "ideal": "1", "cap": 2},
    {"grp": 2, "ideal": "3.4", "cap": 3},
    {"grp": 3, "ideal": "1.6", "cap": 2},
]


def case(real_no, priority, received_at, independent=None, approved=(), late=None):
    return Case(real_no, priority, received_at, independent, tuple(approved), late)


def small_batch_cases():
    """The batch from the specification: ideal 1, 3.4, 1.6 with a budget of 6.

    Group 1 has one independent case and one case it shares with groups 2 and
    3. Group 2 has three independent cases, group 3 has two.
    """
    return [
        case("A-1", 1, "2026-01-01T00:00:00Z", independent=1, approved=(2, 3)),
        case("B-2", 2, "2026-01-02T00:00:00Z", approved=(1, 2, 3)),
        case("C-3", 3, "2026-01-03T00:00:00Z", independent=2),
        case("D-4", 4, "2026-01-04T00:00:00Z", independent=2),
        case("E-5", 5, "2026-01-05T00:00:00Z", independent=2),
        case("F-6", 6, "2026-01-06T00:00:00Z", independent=3),
        case("G-7", 7, "2026-01-07T00:00:00Z", independent=3),
    ]


def test_spec_example_allocates_one_three_two():
    groups = [Group(1, Fraction("1"), 2),
              Group(2, Fraction("3.4"), 3),
              Group(3, Fraction("1.6"), 2)]
    allocation = allocate(groups, small_batch_cases(), 6)
    assert allocation.counts == {1: 1, 2: 3, 3: 2}
    assert allocation.total == 6
    # |1-1| + |3-3.4| + |2-1.6| = 0.8
    assert allocation.deviation == Fraction(4, 5)


def test_shared_case_counts_once_even_when_two_groups_are_eligible():
    groups = [Group(1, Fraction(1), 1),
              Group(2, Fraction(1), 1)]
    shared = case("S", 1, "2026-01-01", approved=(1, 2))
    allocation = allocate(groups, [shared], 2)
    assert allocation.total == 1
    assert sum(allocation.counts.values()) == 1
    assert [(pair[0].real_no, pair[1]) for pair in allocation.assigned] == [("S", 1)]


def test_shared_case_cannot_exceed_a_group_cap():
    groups = [Group(1, Fraction(1), 1),
              Group(2, Fraction(1), 1)]
    cases = [case("S", 1, "2026-01-01", approved=(1, 2)),
             case("T", 2, "2026-01-02", approved=(1, 2))]
    allocation = allocate(groups, cases, 4)
    assert allocation.total == 2
    assert allocation.counts == {1: 1, 2: 1}


def test_budget_is_a_hard_limit():
    groups = [Group(1, Fraction(5), 5)]
    allocation = allocate(groups, [case("c", 1, "2026-01-01", independent=1)], 1)
    assert allocation.total == 1
    many = allocate(
        groups,
        [case(f"c{i}", i, f"2026-01-0{i}", independent=1) for i in range(1, 6)],
        2,
    )
    assert many.total == 2


@pytest.mark.parametrize("budget", [1, 2, 3, 4, 5, 6, 7, 8])
def test_fullest_allocation_wins_over_closer_deviation(budget):
    groups = [Group(1, Fraction(1), 4),
              Group(2, Fraction(4), 4)]
    cases = [case(f"x{i}", i, "2026-01-01", independent=2) for i in range(4)]
    cases += [case("y", 0, "2026-01-01", independent=1)]
    allocation = allocate(groups, cases, budget)
    assert allocation.total == min(budget, 5)
    if budget >= 5:
        # Both full; the closer one puts y with group 1 and four with group 2
        assert allocation.counts == {1: 1, 2: 4}


def test_deviation_breaks_ties_between_equal_sized_allocations():
    # Both allocations hold two cases. Giving the shared case to group 2 and
    # one independent case to group 1 lands on 1/1, the ideal shares; keeping
    # both in group 1 lands on 2/0. The case close to group 1 in the tie order
    # must not win when the deviation is worse.
    groups = [Group(1, Fraction("1"), 3),
              Group(2, Fraction("1"), 3)]
    cases = [
        case("shared", 1, "2026-01-01", approved=(1, 2)),
        case("only-one", 2, "2026-01-02", independent=1),
    ]
    allocation = allocate(groups, cases, 2)
    assert allocation.total == 2
    assert allocation.counts == {1: 1, 2: 1}
    assert allocation.deviation == 0


def test_tie_break_uses_priority_then_received_then_real_number():
    groups = [Group(1, Fraction("1"), 1),
              Group(2, Fraction("1"), 1)]
    # Same priority: earlier received time wins the seat
    earlier = case("Z", 1, "2026-01-01", approved=(1, 2))
    later = case("Y", 1, "2026-01-02", approved=(1, 2))
    allocation = allocate(groups, [later, earlier], 1)
    assert [pair[0].real_no for pair in allocation.assigned] == ["Z"]
    # Same priority and received time: the real number decides
    alpha = case("A", 1, "2026-01-01", approved=(1, 2))
    beta = case("B", 1, "2026-01-01", approved=(1, 2))
    allocation = allocate(groups, [beta, alpha], 1)
    assert [pair[0].real_no for pair in allocation.assigned] == ["A"]
    # Higher priority comes first regardless
    top = case("C", 0, "2026-01-09", approved=(1, 2))
    allocation = allocate(groups, [earlier, top], 1)
    assert [pair[0].real_no for pair in allocation.assigned] == ["C"]


def test_late_vote_changes_only_the_new_version():
    groups = [Group(1, Fraction("1"), 1),
              Group(2, Fraction("1"), 1)]
    original = case("S", 1, "2026-01-01", independent=1)
    with_late = case("S", 1, "2026-01-01", independent=1, late=2)
    assert allocate(groups, [original], 1).seats(1) == 1
    assert allocate(groups, [with_late], 1).seats(2) == 1
    # Without the late vote the old scope is recovered exactly
    old = allocate(groups, [with_late], 1, include_late=False)
    assert old.seats(1) == 1 and old.seats(2) == 0


@pytest_asyncio.fixture
async def weekly_ds():
    ds = Datasette(memory=True)
    await ds.invoke_startup()
    await upsert_batch(
        ds, "small", "Small batch", 6, "2026-01-10T00:00:00Z", GROUPS
    )
    await file_case(
        ds,
        "small",
        "A-1",
        1,
        "2026-01-01T00:00:00Z",
        independent_group=1,
        approved_groups=(2, 3),
        filings=[("intake", "F-100"), ("helpdesk", "H-9"), ("appeals", "P-7")],
    )
    await file_case(
        ds, "small", "B-2", 2, "2026-01-02T00:00:00Z", approved_groups=(1, 2, 3)
    )
    for index, real_no in enumerate(("C-3", "D-4", "E-5"), start=3):
        await file_case(
            ds,
            "small",
            real_no,
            index,
            f"2026-01-0{index}T00:00:00Z",
            independent_group=2,
        )
    for index, real_no in enumerate(("F-6", "G-7"), start=6):
        await file_case(
            ds,
            "small",
            real_no,
            index,
            f"2026-01-0{index}T00:00:00Z",
            independent_group=3,
        )
    yield ds
    ds.close()


async def test_case_reported_three_times_is_filed_once(weekly_ds):
    response = await weekly_ds.client.get("/-/weekly/small.json")
    assert response.status_code == 200
    data = response.json()
    # Three filings, one real case
    assert data["filings"]["A-1"] == 3
    assert len(data["allocation"]["cases"]) == 6
    assert sum(1 for row in data["allocation"]["cases"] if row["real_no"] == "A-1") == 1


async def test_weekly_page_publishes_one_three_two(weekly_ds):
    data = (await weekly_ds.client.get("/-/weekly/small.json")).json()
    allocation = data["allocation"]
    assert allocation["total"] == 6
    assert [group["seats"] for group in allocation["groups"]] == [1, 3, 2]
    assert allocation["deviation"] == pytest.approx(0.8)
    html = (await weekly_ds.client.get("/-/weekly/small")).text
    assert "Group 2" in html
    assert "deviation 0.8" in html


async def test_signed_version_freezes_list_header_drilldown_and_csv(weekly_ds):
    signed = (await weekly_ds.client.post("/-/weekly/small/sign")).json()
    assert signed["revision"] == 1
    page = (await weekly_ds.client.get("/-/weekly/small/archive/1")).text
    group = (await weekly_ds.client.get("/-/weekly/small/archive/1/group/3")).text
    response = await weekly_ds.client.get("/-/weekly/small/archive/1.csv")
    assert response.status_code == 200
    rows = list(csv.DictReader(io.StringIO(response.text)))
    assert {row["revision"] for row in rows} == {"1"}
    assert {row["batch"] for row in rows} == {"small"}
    # A-1 is group 1 in this version and its group 3 drill-down does not hold it
    assert [row for row in rows if row["real_no"] == "A-1"][0]["group"] == "1"
    assert "A-1" not in group
    assert "signed r1" in page


async def test_late_vote_only_changes_the_new_version(weekly_ds):
    await weekly_ds.client.post("/-/weekly/small/sign")
    old_page = (await weekly_ds.client.get("/-/weekly/small/archive/1")).text
    old_csv = (await weekly_ds.client.get("/-/weekly/small/archive/1.csv")).text
    old_group = (await weekly_ds.client.get("/-/weekly/small/archive/1/group/1")).text
    response = await weekly_ds.client.post(
        "/-/weekly/small/late-vote", json={"real_no": "A-1", "group": 3}
    )
    assert response.status_code == 200
    assert response.json()["revision"] == 2
    # The earlier version's page, header, drill-down and CSV are unchanged
    assert (await weekly_ds.client.get("/-/weekly/small/archive/1")).text == old_page
    assert (await weekly_ds.client.get("/-/weekly/small/archive/1.csv")).text == old_csv
    assert (
        await weekly_ds.client.get("/-/weekly/small/archive/1/group/1")
    ).text == old_group
    # The new version honours the late responsibility
    new_csv = (await weekly_ds.client.get("/-/weekly/small/archive/2.csv")).text
    row = [line for line in new_csv.splitlines() if "A-1" in line][0]
    assert row.split(",")[3] == "3"
    assert ",".join(row.split(",")[:2]) == "small,2"


async def test_reissuing_after_a_claim_keeps_totals_and_signed_evidence(weekly_ds):
    await weekly_ds.client.post("/-/weekly/small/sign")
    evidence = (await weekly_ds.client.get("/-/weekly/small/archive/1")).text
    assert "evidence" in evidence
    response = await weekly_ds.client.post("/-/weekly/small/claim/C-3")
    assert response.status_code == 200
    # The claimed case is not offered again; the spare case G-7 takes its seat
    data = (await weekly_ds.client.get("/-/weekly/small.json")).json()
    assert "C-3" not in {case["real_no"] for case in data["allocation"]["cases"]}
    assert "G-7" in {case["real_no"] for case in data["allocation"]["cases"]}
    assert "C-3" in data["claimed"]
    resigned = (await weekly_ds.client.post("/-/weekly/small/sign")).json()
    assert resigned["revision"] == 2
    # The older version's page and body are still there, with the same totals
    assert (await weekly_ds.client.get("/-/weekly/small/archive/1")).text == evidence
    versions = (
        await weekly_ds.client.get("/-/weekly/small/archive.json")
    ).json()["versions"]
    assert [version["revision"] for version in versions] == [1, 2]
    assert versions[0]["total"] == 6
    assert versions[1]["total"] == 6
    assert versions[1]["claimed"] == 1


async def test_archived_version_exports_match_the_version_shown(weekly_ds):
    await weekly_ds.client.post("/-/weekly/small/sign")
    await weekly_ds.client.post(
        "/-/weekly/small/late-vote", json={"real_no": "A-1", "group": 3}
    )
    signed = (await weekly_ds.client.get("/-/weekly/small/archive/1")).text
    # The CSV for r1 carries A-1 with group 1, from the stored body
    rows = list(
        csv.DictReader(
            io.StringIO((await weekly_ds.client.get("/-/weekly/small/archive/1.csv")).text)
        )
    )
    assert [row["group"] for row in rows if row["real_no"] == "A-1"] == ["1"]
    assert "signed r1" in signed


def test_csv_renders_from_the_stored_report_only():
    report = {
        "batch": "b",
        "revision": 3,
        "cases": [
            {"real_no": "one", "group": 1, "priority": 1, "received_at": "2026-01-01"},
            {"real_no": "two", "group": 2, "priority": 2, "received_at": "2026-01-02"},
        ],
    }
    text = report_csv(report)
    assert text.splitlines()[0] == "batch,revision,real_no,group,priority,received_at"
    assert "b,3,one,1,1,2026-01-01" in text
    assert "two" not in report_csv(report, group=1)
