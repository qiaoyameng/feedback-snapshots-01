"""
Core logic for the new-customer repurchase curve.

Concepts
--------
- Day ages are archived by store-local calendar day. The business day of a
  customer's first valid purchase is day 0.
- Every published version has an actual issuance time (``issued_at``). An
  order is *visible* in a version when it was recorded (signed into the
  system) before the version was issued, and *valid* when it is visible and
  its cancellation (if any) was recorded after the version was issued.
  Backfilled orders and cancellations therefore only take effect in newly
  signed versions; old versions can be re-checked under their original
  eligibility.
- For each day N the curve distinguishes three groups:
    * ``reached`` - customers observed through day age N (denominator)
    * ``not_yet_observed`` - cohort customers not yet observed for N days
    * ``repurchased`` - reached customers whose first repeat purchase
      happened by day age N (cumulative numerator: a day-2 repurchase
      still counts in the day-7 numerator)
- Orders live in physical monthly partitions (by store-local placed month).
  Computing one cohort only reads that cohort's assignment rows plus the
  partitions from the cohort month forward - correcting a single cohort
  never expands the read range to unrelated cohorts from the rest of the
  year.
"""

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

SCHEMA = """
CREATE TABLE IF NOT EXISTS repurchase_stores (
    store_id TEXT PRIMARY KEY,
    timezone TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS repurchase_partitions (
    partition TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS repurchase_order_index (
    order_id TEXT PRIMARY KEY,
    partition TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS repurchase_versions (
    version_id INTEGER PRIMARY KEY AUTOINCREMENT,
    issued_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS repurchase_cohort_assignments (
    version_id INTEGER NOT NULL,
    customer_id TEXT NOT NULL,
    store_id TEXT NOT NULL,
    first_order_id TEXT NOT NULL,
    day0 TEXT NOT NULL,
    cohort_month TEXT NOT NULL,
    PRIMARY KEY (version_id, customer_id)
);
CREATE INDEX IF NOT EXISTS repurchase_assignments_cohort
    ON repurchase_cohort_assignments (version_id, cohort_month);
"""

ORDER_TABLE_SCHEMA = """
CREATE TABLE IF NOT EXISTS {table} (
    order_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    store_id TEXT NOT NULL,
    placed_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    cancelled_at TEXT
)
"""

# SQLite versions back to 3.25 allow at most 999 bound variables by default.
IN_CHUNK_SIZE = 500


def parse_ts(value):
    """Parse an ISO-8601 timestamp and normalize to an aware UTC datetime."""
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def fmt_ts(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def local_date(utc_dt, tz_name):
    return utc_dt.astimezone(ZoneInfo(tz_name)).date()


def month_of(day):
    return "{:04d}-{:02d}".format(day.year, day.month)


def partition_for_month(month):
    return "repurchase_orders_" + month.replace("-", "")


def month_for_partition(partition):
    suffix = partition.removeprefix("repurchase_orders_")
    return "{}-{}".format(suffix[:4], suffix[4:])


def months_between(start_month, end_month):
    """Inclusive list of YYYY-MM months from start to end."""
    start_year, start_mon = (int(part) for part in start_month.split("-"))
    end_year, end_mon = (int(part) for part in end_month.split("-"))
    months = []
    year, mon = start_year, start_mon
    while (year, mon) <= (end_year, end_mon):
        months.append("{:04d}-{:02d}".format(year, mon))
        mon += 1
        if mon == 13:
            year, mon = year + 1, 1
    return months


async def ensure_schema(db):
    await db.execute_write_script(SCHEMA)


async def add_store(db, store_id, tz_name):
    # Validate the timezone eagerly so bad data never reaches day-age math.
    ZoneInfo(tz_name)
    await db.execute_write(
        "INSERT OR REPLACE INTO repurchase_stores (store_id, timezone) VALUES (?, ?)",
        [store_id, tz_name],
    )


async def _stores(db):
    rows = await db.execute("SELECT store_id, timezone FROM repurchase_stores")
    return {row["store_id"]: row["timezone"] for row in rows.rows}


async def ingest_order(
    db, order_id, customer_id, store_id, placed_at, recorded_at, cancelled_at=None
):
    """
    Record an order. Delivery is idempotent: the same order_id delivered
    twice is stored (and therefore counted) only once.

    ``placed_at`` is when the transaction happened, ``recorded_at`` is when
    the record was signed into the system (a backfilled order has a past
    ``placed_at`` but a current ``recorded_at``). ``cancelled_at`` is the
    time a cancellation was recorded, if already known.

    Returns True if the order was newly stored.
    """
    placed = parse_ts(placed_at)
    recorded = parse_ts(recorded_at)
    cancelled = parse_ts(cancelled_at) if cancelled_at else None
    stores = await _stores(db)
    tz_name = stores[store_id]
    month = month_of(local_date(placed, tz_name))
    partition = partition_for_month(month)

    def work(conn):
        conn.execute(
            "INSERT OR IGNORE INTO repurchase_partitions (partition) VALUES (?)",
            [partition],
        )
        conn.execute(ORDER_TABLE_SCHEMA.format(table=partition))
        cursor = conn.execute(
            "INSERT OR IGNORE INTO repurchase_order_index (order_id, partition)"
            " VALUES (?, ?)",
            [order_id, partition],
        )
        if cursor.rowcount == 0:
            return False
        conn.execute(
            "INSERT INTO {} (order_id, customer_id, store_id, placed_at,"
            " recorded_at, cancelled_at) VALUES (?, ?, ?, ?, ?, ?)".format(partition),
            [
                order_id,
                customer_id,
                store_id,
                fmt_ts(placed),
                fmt_ts(recorded),
                fmt_ts(cancelled) if cancelled else None,
            ],
        )
        return True

    return await db.execute_write_fn(work)


async def cancel_order(db, order_id, cancelled_at):
    """
    Record a cancellation for an existing order. The cancellation only
    affects versions signed after ``cancelled_at``; versions issued before
    it still treat the order as valid.
    """
    cancelled = fmt_ts(parse_ts(cancelled_at))

    def work(conn):
        row = conn.execute(
            "SELECT partition FROM repurchase_order_index WHERE order_id = ?",
            [order_id],
        ).fetchone()
        if row is None:
            raise KeyError("unknown order_id: {}".format(order_id))
        partition = row[0]
        conn.execute(
            "UPDATE {} SET cancelled_at = COALESCE(cancelled_at, ?)"
            " WHERE order_id = ?".format(partition),
            [cancelled, order_id],
        )

    await db.execute_write_fn(work)


async def sign_version(db, issued_at):
    """
    Sign a new published version at ``issued_at`` and snapshot every
    customer's cohort assignment: their earliest valid transaction recorded
    before this version, the store-local business day of that transaction
    (day 0) and the resulting cohort month.
    """
    issued = fmt_ts(parse_ts(issued_at))

    def work(conn):
        version_id = conn.execute(
            "INSERT INTO repurchase_versions (issued_at) VALUES (?)", [issued]
        ).lastrowid
        stores = dict(conn.execute("SELECT store_id, timezone FROM repurchase_stores"))
        partitions = [
            row[0]
            for row in conn.execute(
                "SELECT partition FROM repurchase_partitions ORDER BY partition"
            )
        ]
        first_orders = {}
        for partition in partitions:
            for row in conn.execute(
                "SELECT order_id, customer_id, store_id, placed_at FROM {}".format(
                    partition
                )
                + " WHERE recorded_at <= ?"
                " AND (cancelled_at IS NULL OR cancelled_at > ?)",
                [issued, issued],
            ):
                order_id, customer_id, store_id, placed_at = row
                current = first_orders.get(customer_id)
                if current is None or (placed_at, order_id) < (
                    current[0],
                    current[1],
                ):
                    first_orders[customer_id] = (placed_at, order_id, store_id)
        for customer_id, (placed_at, order_id, store_id) in first_orders.items():
            day0 = local_date(parse_ts(placed_at), stores[store_id])
            conn.execute(
                "INSERT INTO repurchase_cohort_assignments (version_id,"
                " customer_id, store_id, first_order_id, day0, cohort_month)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                [
                    version_id,
                    customer_id,
                    store_id,
                    order_id,
                    day0.isoformat(),
                    month_of(day0),
                ],
            )
        return version_id

    return await db.execute_write_fn(work)


async def latest_version_id(db):
    row = await db.execute("SELECT MAX(version_id) FROM repurchase_versions")
    return row.single_value()


async def _version_issued_at(db, version_id):
    row = await db.execute(
        "SELECT issued_at FROM repurchase_versions WHERE version_id = ?", [version_id]
    )
    rows = row.rows
    if not rows:
        raise KeyError("unknown version_id: {}".format(version_id))
    return rows[0]["issued_at"]


async def _valid_orders_for_customers(db, customer_ids, months, issued_at):
    """
    Read valid, visible orders for the given customers from exactly the
    partitions covering ``months`` - nothing else. Returns (orders,
    partitions_scanned) where each order is a dict.
    """
    partitions = {
        row["partition"]
        for row in (await db.execute("SELECT partition FROM repurchase_partitions")).rows
    }
    scanned = []
    orders = []
    for month in months:
        partition = partition_for_month(month)
        if partition not in partitions:
            continue
        scanned.append(month)
        for start in range(0, len(customer_ids), IN_CHUNK_SIZE):
            chunk = customer_ids[start : start + IN_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            rows = await db.execute(
                "SELECT order_id, customer_id, store_id, placed_at, recorded_at,"
                " cancelled_at FROM {} WHERE customer_id IN ({})".format(
                    partition, placeholders
                )
                + " AND recorded_at <= ?"
                " AND (cancelled_at IS NULL OR cancelled_at > ?)",
                [*chunk, issued_at, issued_at],
            )
            orders.extend(
                {key: row[key] for key in row.keys()} for row in rows.rows
            )
    return orders, scanned


async def _cohort_details(db, version_id, cohort_month):
    """
    Per-customer details for one cohort in one version, plus the list of
    partitions actually read.
    """
    issued_at = await _version_issued_at(db, version_id)
    issued_dt = parse_ts(issued_at)
    stores = await _stores(db)
    assignments = (
        await db.execute(
            "SELECT customer_id, store_id, first_order_id, day0"
            " FROM repurchase_cohort_assignments"
            " WHERE version_id = ? AND cohort_month = ? ORDER BY customer_id",
            [version_id, cohort_month],
        )
    ).rows
    if not assignments:
        return [], issued_at, []

    end_month = max(
        month_of(local_date(issued_dt, stores[row["store_id"]]))
        for row in assignments
    )
    months = months_between(cohort_month, end_month)
    customer_ids = [row["customer_id"] for row in assignments]
    orders, partitions_scanned = await _valid_orders_for_customers(
        db, customer_ids, months, issued_at
    )

    orders_by_customer = {}
    for order in orders:
        orders_by_customer.setdefault(order["customer_id"], []).append(order)

    details = []
    for row in assignments:
        customer_id = row["customer_id"]
        tz_name = stores[row["store_id"]]
        day0 = date.fromisoformat(row["day0"])
        observed_age = (local_date(issued_dt, tz_name) - day0).days
        customer_orders = []
        for order in sorted(
            orders_by_customer.get(customer_id, []),
            key=lambda order: (order["placed_at"], order["order_id"]),
        ):
            order_day = local_date(
                parse_ts(order["placed_at"]), stores[order["store_id"]]
            )
            customer_orders.append(
                {
                    "order_id": order["order_id"],
                    "store_id": order["store_id"],
                    "placed_at": order["placed_at"],
                    "day_age": (order_day - day0).days,
                    "is_first": order["order_id"] == row["first_order_id"],
                }
            )
        repeat_ages = [
            order["day_age"] for order in customer_orders if not order["is_first"]
        ]
        details.append(
            {
                "customer_id": customer_id,
                "store_id": row["store_id"],
                "first_order_id": row["first_order_id"],
                "day0": row["day0"],
                "observed_day_age": observed_age,
                "first_repurchase_age": min(repeat_ages) if repeat_ages else None,
                "orders": customer_orders,
            }
        )
    return details, issued_at, partitions_scanned


async def compute_curve(db, version_id, cohort_month, max_day):
    """
    Curve points for one cohort in one version. Each point separates
    customers who reached the day age, those not yet observed that long,
    and those who had repurchased by that day age.
    """
    details, issued_at, partitions_scanned = await _cohort_details(
        db, version_id, cohort_month
    )
    points = []
    for day in range(max_day + 1):
        reached = [d for d in details if d["observed_day_age"] >= day]
        repurchased = [
            d
            for d in reached
            if d["first_repurchase_age"] is not None
            and d["first_repurchase_age"] <= day
        ]
        points.append(
            {
                "day": day,
                "reached": len(reached),
                "not_yet_observed": len(details) - len(reached),
                "repurchased": len(repurchased),
            }
        )
    return {
        "version": version_id,
        "issued_at": issued_at,
        "cohort": cohort_month,
        "cohort_size": len(details),
        "points": points,
        "partitions_scanned": partitions_scanned,
    }


async def drill_down(db, version_id, cohort_month, day, after=None, limit=100):
    """
    Customer-level drill-down for one curve point, with keyset pagination
    on customer_id so a customer is never counted twice across pages.
    """
    details, issued_at, partitions_scanned = await _cohort_details(
        db, version_id, cohort_month
    )
    if after is not None:
        details = [d for d in details if d["customer_id"] > after]
    page = details[: limit + 1]
    has_more = len(page) > limit
    page = page[:limit]

    rows = []
    for detail in page:
        if detail["observed_day_age"] < day:
            status = "not_yet_observed"
        elif (
            detail["first_repurchase_age"] is not None
            and detail["first_repurchase_age"] <= day
        ):
            status = "repurchased"
        else:
            status = "observed_not_repurchased"
        rows.append(
            {
                "customer_id": detail["customer_id"],
                "store_id": detail["store_id"],
                "day0": detail["day0"],
                "observed_day_age": detail["observed_day_age"],
                "first_repurchase_age": detail["first_repurchase_age"],
                "status": status,
                "orders": detail["orders"],
            }
        )
    next_cursor = page[-1]["customer_id"] if has_more and page else None
    return {
        "version": version_id,
        "issued_at": issued_at,
        "cohort": cohort_month,
        "day": day,
        "rows": rows,
        "next_cursor": next_cursor,
        "partitions_scanned": partitions_scanned,
    }


async def drill_down_all(db, version_id, cohort_month, day):
    """Unpaginated drill-down rows (used for CSV export of the same roster)."""
    rows = []
    after = None
    while True:
        page = await drill_down(db, version_id, cohort_month, day, after=after)
        rows.extend(page["rows"])
        if page["next_cursor"] is None:
            return rows
        after = page["next_cursor"]
