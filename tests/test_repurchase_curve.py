import pytest
from datasette.app import Datasette

from repurchase_curve import core
from repurchase_curve.plugin import RepurchasePlugin


@pytest.fixture
async def ds():
    instance = Datasette(memory=True)
    instance.add_memory_database("repurchase")
    await instance.invoke_startup()
    db = instance.get_database("repurchase")
    await core.ensure_schema(db)
    await core.add_store(db, "store-utc", "UTC")
    instance.pm.register(RepurchasePlugin("repurchase"), name="repurchase_curve")
    try:
        yield instance
    finally:
        instance.pm.unregister(name="repurchase_curve")
        instance.close()


@pytest.fixture
def db(ds):
    return ds.get_database("repurchase")


def point(curve, day):
    return next(p for p in curve["points"] if p["day"] == day)


async def test_curve_excludes_under_observed_customers_from_denominator(db):
    # Customer A has been observed for 10 days, customer B only for 2.
    # The day-7 point must not count B in its denominator.
    await core.ingest_order(db, "o-a1", "cust-a", "store-utc", "2026-06-05T10:00:00", "2026-06-05T10:05:00")
    await core.ingest_order(db, "o-b1", "cust-b", "store-utc", "2026-06-13T10:00:00", "2026-06-13T10:05:00")
    version = await core.sign_version(db, "2026-06-15T12:00:00")

    curve = await core.compute_curve(db, version, "2026-06", max_day=10)

    day7 = point(curve, 7)
    assert day7["reached"] == 1
    assert day7["not_yet_observed"] == 1
    assert day7["reached"] + day7["not_yet_observed"] == curve["cohort_size"] == 2
    day2 = point(curve, 2)
    assert day2["reached"] == 2
    assert day2["not_yet_observed"] == 0


async def test_repurchase_numerator_is_cumulative(db):
    # A customer who repurchased on day 2 still counts in the day-7
    # numerator, provided they have been observed through day 7.
    await core.ingest_order(db, "o-a1", "cust-a", "store-utc", "2026-06-05T10:00:00", "2026-06-05T10:05:00")
    await core.ingest_order(db, "o-a2", "cust-a", "store-utc", "2026-06-07T09:00:00", "2026-06-07T09:05:00")
    version = await core.sign_version(db, "2026-06-15T12:00:00")

    curve = await core.compute_curve(db, version, "2026-06", max_day=10)

    assert point(curve, 1)["repurchased"] == 0
    assert point(curve, 2)["repurchased"] == 1
    assert point(curve, 7)["repurchased"] == 1
    assert point(curve, 7)["reached"] == 1


async def test_refunded_first_order_only_changes_new_versions(db):
    await core.ingest_order(db, "o-c1", "cust-c", "store-utc", "2026-06-01T10:00:00", "2026-06-01T10:05:00")
    await core.ingest_order(db, "o-c2", "cust-c", "store-utc", "2026-06-03T10:00:00", "2026-06-03T10:05:00")
    version1 = await core.sign_version(db, "2026-06-15T12:00:00")

    # The first order is refunded after version 1 was issued.
    await core.cancel_order(db, "o-c1", "2026-06-16T09:00:00")
    version2 = await core.sign_version(db, "2026-06-20T12:00:00")

    curve_v1 = await core.compute_curve(db, version1, "2026-06", max_day=10)
    # The old version can still be re-checked under its original
    # eligibility: denominator and numerator are unchanged.
    assert point(curve_v1, 3)["reached"] == 1
    assert point(curve_v1, 3)["repurchased"] == 1

    curve_v2 = await core.compute_curve(db, version2, "2026-06", max_day=20)
    # In the new version the repeat purchase becomes the first valid order,
    # so the customer's day 0 moves and nothing counts as a repurchase.
    assert curve_v2["cohort_size"] == 1
    assert point(curve_v2, 20)["repurchased"] == 0
    drill = await core.drill_down(db, version2, "2026-06", day=0)
    assert drill["rows"][0]["day0"] == "2026-06-03"


async def test_backfilled_order_only_counts_in_new_versions(db):
    await core.ingest_order(db, "o-e1", "cust-e", "store-utc", "2026-06-10T10:00:00", "2026-06-10T10:05:00")
    version1 = await core.sign_version(db, "2026-06-15T12:00:00")

    # A backfilled order: placed before version 1 was issued, but only
    # recorded afterwards.
    await core.ingest_order(db, "o-e0", "cust-e", "store-utc", "2026-06-02T10:00:00", "2026-06-16T08:00:00")
    # A fully late customer, also invisible to version 1.
    await core.ingest_order(db, "o-d1", "cust-d", "store-utc", "2026-05-28T10:00:00", "2026-06-16T08:00:00")
    version2 = await core.sign_version(db, "2026-06-20T12:00:00")

    drill_v1 = await core.drill_down(db, version1, "2026-06", day=0)
    assert [row["customer_id"] for row in drill_v1["rows"]] == ["cust-e"]
    assert drill_v1["rows"][0]["day0"] == "2026-06-10"
    may_v1 = await core.compute_curve(db, version1, "2026-05", max_day=0)
    assert may_v1["cohort_size"] == 0

    drill_v2 = await core.drill_down(db, version2, "2026-06", day=0)
    assert [row["customer_id"] for row in drill_v2["rows"]] == ["cust-e"]
    # The backfilled order moves the observation start earlier.
    assert drill_v2["rows"][0]["day0"] == "2026-06-02"
    may_v2 = await core.compute_curve(db, version2, "2026-05", max_day=0)
    assert may_v2["cohort_size"] == 1


async def test_day_zero_uses_store_local_business_day(ds):
    db = ds.get_database("repurchase")
    await core.add_store(db, "store-shanghai", "Asia/Shanghai")
    # 2026-06-05 16:30 UTC is already 2026-06-06 00:30 in Shanghai.
    await core.ingest_order(db, "o-s1", "cust-s", "store-shanghai", "2026-06-05T16:30:00", "2026-06-05T17:00:00")
    version = await core.sign_version(db, "2026-06-15T12:00:00")

    drill = await core.drill_down(db, version, "2026-06", day=0)
    assert drill["rows"][0]["day0"] == "2026-06-06"
    # Issued 2026-06-15 12:00 UTC = 2026-06-15 20:00 local: 9 local days
    # after day 0.
    assert drill["rows"][0]["observed_day_age"] == 9


async def test_duplicate_delivery_counts_customer_once(db):
    await core.ingest_order(db, "o-a1", "cust-a", "store-utc", "2026-06-05T10:00:00", "2026-06-05T10:05:00")
    again = await core.ingest_order(db, "o-a1", "cust-a", "store-utc", "2026-06-05T10:00:00", "2026-06-05T10:05:00")
    assert again is False
    version = await core.sign_version(db, "2026-06-15T12:00:00")

    curve = await core.compute_curve(db, version, "2026-06", max_day=3)
    assert curve["cohort_size"] == 1
    assert point(curve, 3)["reached"] == 1


async def test_pagination_never_counts_customer_twice(db):
    for index in range(5):
        await core.ingest_order(
            db,
            "o-{}".format(index),
            "cust-{}".format(index),
            "store-utc",
            "2026-06-05T10:00:00",
            "2026-06-05T10:05:00",
        )
    version = await core.sign_version(db, "2026-06-15T12:00:00")

    seen = []
    after = None
    while True:
        page = await core.drill_down(db, version, "2026-06", day=3, after=after, limit=2)
        seen.extend(row["customer_id"] for row in page["rows"])
        if page["next_cursor"] is None:
            break
        after = page["next_cursor"]
    assert len(seen) == len(set(seen)) == 5


async def test_correcting_one_cohort_does_not_read_other_cohorts(db):
    # One cohort per month for a whole year.
    for month in range(1, 13):
        await core.ingest_order(
            db,
            "o-m{:02d}".format(month),
            "cust-m{:02d}".format(month),
            "store-utc",
            "2026-{:02d}-01T10:00:00".format(month),
            "2026-{:02d}-01T10:05:00".format(month),
        )
    # The June customer repurchases in September.
    await core.ingest_order(db, "o-m06b", "cust-m06", "store-utc", "2026-09-10T10:00:00", "2026-09-10T10:05:00")
    version = await core.sign_version(db, "2026-12-20T12:00:00")

    curve = await core.compute_curve(db, version, "2026-06", max_day=7)

    # The report only reads partitions from the corrected cohort forward,
    # never the unrelated cohorts from earlier in the year.
    assert curve["partitions_scanned"] == [
        "2026-{:02d}".format(month) for month in range(6, 13)
    ]
    # ...and the later repurchase is still found.
    assert point(curve, 7)["repurchased"] == 0
    drill = await core.drill_down(db, version, "2026-06", day=101)
    assert drill["rows"][0]["first_repurchase_age"] == 101


async def test_drilldown_shows_orders_and_effective_day_age(db):
    await core.ingest_order(db, "o-a1", "cust-a", "store-utc", "2026-06-05T10:00:00", "2026-06-05T10:05:00")
    await core.ingest_order(db, "o-a2", "cust-a", "store-utc", "2026-06-08T10:00:00", "2026-06-08T10:05:00")
    version = await core.sign_version(db, "2026-06-15T12:00:00")

    drill = await core.drill_down(db, version, "2026-06", day=7)
    (row,) = drill["rows"]
    assert row["status"] == "repurchased"
    assert row["observed_day_age"] == 10
    assert row["first_repurchase_age"] == 3
    assert [
        (order["order_id"], order["day_age"], order["is_first"])
        for order in row["orders"]
    ] == [("o-a1", 0, True), ("o-a2", 3, False)]


async def test_open_pages_keep_version_after_midday_update(ds):
    db = ds.get_database("repurchase")
    await core.ingest_order(db, "o-a1", "cust-a", "store-utc", "2026-06-05T10:00:00", "2026-06-05T10:05:00")
    await core.ingest_order(db, "o-b1", "cust-b", "store-utc", "2026-06-06T10:00:00", "2026-06-06T10:05:00")
    await core.sign_version(db, "2026-06-15T12:00:00")

    # Opening the curve without a version redirects to the pinned URL.
    response = await ds.client.get("/-/repurchase/curve?cohort=2026-06")
    assert response.status_code == 302
    assert "version=1" in response.headers["location"]

    curve_v1 = (await ds.client.get("/-/repurchase/curve?cohort=2026-06&version=1")).json()
    assert point(curve_v1, 7)["reached"] == 2

    drill_v1 = (await ds.client.get("/-/repurchase/drilldown?cohort=2026-06&day=7&version=1")).json()
    csv_url = drill_v1["links"]["csv"]
    assert "version=1" in csv_url
    csv_v1 = (await ds.client.get(csv_url)).text

    # Midday update: new data arrives and a new version is signed.
    await core.ingest_order(db, "o-c1", "cust-c", "store-utc", "2026-06-07T10:00:00", "2026-06-15T13:00:00")
    await core.cancel_order(db, "o-b1", "2026-06-15T13:30:00")
    await core.sign_version(db, "2026-06-15T14:00:00")

    # The already-open page keeps its version, denominator and roster.
    curve_v1_after = (await ds.client.get("/-/repurchase/curve?cohort=2026-06&version=1")).json()
    assert curve_v1_after == curve_v1
    drill_v1_after = (await ds.client.get("/-/repurchase/drilldown?cohort=2026-06&day=7&version=1")).json()
    assert [row["customer_id"] for row in drill_v1_after["rows"]] == [
        row["customer_id"] for row in drill_v1["rows"]
    ]
    assert (await ds.client.get(csv_url)).text == csv_v1

    # The new version reflects the backfill and the cancellation.
    curve_v2 = (await ds.client.get("/-/repurchase/curve?cohort=2026-06&version=2")).json()
    assert curve_v2["cohort_size"] == 2  # cust-a and cust-c, cust-b refunded
    drill_v2 = (await ds.client.get("/-/repurchase/drilldown?cohort=2026-06&day=7&version=2")).json()
    assert [row["customer_id"] for row in drill_v2["rows"]] == ["cust-a", "cust-c"]


async def test_csv_matches_paginated_roster(ds):
    db = ds.get_database("repurchase")
    for index in range(5):
        await core.ingest_order(
            db,
            "o-{}".format(index),
            "cust-{}".format(index),
            "store-utc",
            "2026-06-05T10:00:00",
            "2026-06-05T10:05:00",
        )
    await core.sign_version(db, "2026-06-15T12:00:00")

    # Page through the drilldown following the emitted next links.
    seen = []
    url = "/-/repurchase/drilldown?cohort=2026-06&day=3&version=1&limit=2"
    while True:
        page = (await ds.client.get(url)).json()
        seen.extend(row["customer_id"] for row in page["rows"])
        if "next" not in page["links"]:
            break
        assert "version=1" in page["links"]["next"]
        url = page["links"]["next"]
    assert len(seen) == len(set(seen)) == 5

    response = await ds.client.get("/-/repurchase/drilldown.csv?cohort=2026-06&day=3&version=1")
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    lines = response.text.strip().splitlines()
    assert lines[0].startswith("customer_id,")
    csv_customers = sorted(line.split(",")[0] for line in lines[1:])
    assert csv_customers == sorted(seen)


async def test_unknown_version_is_a_404(ds):
    db = ds.get_database("repurchase")
    await core.ingest_order(db, "o-a1", "cust-a", "store-utc", "2026-06-05T10:00:00", "2026-06-05T10:05:00")
    await core.sign_version(db, "2026-06-15T12:00:00")
    response = await ds.client.get("/-/repurchase/curve?cohort=2026-06&version=99")
    assert response.status_code == 404
