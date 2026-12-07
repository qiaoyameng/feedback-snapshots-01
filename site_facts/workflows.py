"""站点事实库的两条业务工作流与报表冻结。

* :func:`ingest_event` —— 日常入仓：逐行写入事实，立即用统一入口做归属，
  返回日常回单（事实 ID、实际采用的归属、是否待补）。
* :func:`recompute_site` / :func:`recompute_all` —— 补过历史维度后的夜间重算：
  按站点把该站全部事实作为一个批次，仍逐事实调用同一个 :func:`resolve_dimension`，
  并对 ``attribution`` 做幂等 upsert；重复执行不会新增归属行。
* :func:`issue_report` —— 签发报表时把当前归属冻结进 ``report_attribution``，
  快照只插入不覆盖，因此维度更正之后，已签发报表仍读到原来采用的对象。
* :func:`night_review` —— 夜间复核：首报书冻结归属与当前事实归属逐项对照。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlite_utils import Database

from .dimensions import resolve_dimension


def now_iso() -> str:
    """本机当前时刻的定宽 ISO 字符串（用于记录入库/重算时间）。"""
    return datetime.now().replace(microsecond=0).isoformat(timespec="seconds")


def add_dimension(
    db: Database,
    dim_id: str,
    site: str,
    object_name: str,
    valid_from: str,
    valid_to: Optional[str] = None,
    rev: int = 1,
    source: str = "initial",
    note: Optional[str] = None,
    received_at: Optional[str] = None,
) -> dict[str, Any]:
    """追加一条维度生效段证据（更正也是追加新行，绝不改写旧段）。"""
    record = {
        "dim_id": dim_id,
        "site": site,
        "object_name": object_name,
        "valid_from": valid_from,
        "valid_to": valid_to,
        "rev": rev,
        "source": source,
        "note": note,
        "received_at": received_at or now_iso(),
    }
    db.table("dim_segment").insert(record)
    return record


def _attribute_one(
    db: Database,
    fact_id: str,
    site: str,
    event_time: str,
    updated_at: str,
) -> dict[str, Any]:
    """对单个事实执行统一归属解析并幂等写入当前归属表，返回回单片段。"""
    dimension = resolve_dimension(db, site, event_time)
    if dimension is None:
        record = {
            "fact_id": fact_id,
            "site": site,
            "event_time": event_time,
            "status": "pending",
            "dim_id": None,
            "object_name": None,
            "rev": None,
            "updated_at": updated_at,
        }
        receipt = {
            "fact_id": fact_id,
            "site": site,
            "event_time": event_time,
            "status": "pending",
            "pending": True,
            "dim_id": None,
            "object_name": None,
            "rev": None,
        }
    else:
        record = {
            "fact_id": fact_id,
            "site": site,
            "event_time": event_time,
            "status": "matched",
            "dim_id": dimension["dim_id"],
            "object_name": dimension["object_name"],
            "rev": dimension["rev"],
            "updated_at": updated_at,
        }
        receipt = {
            "fact_id": fact_id,
            "site": site,
            "event_time": event_time,
            "status": "matched",
            "pending": False,
            "dim_id": dimension["dim_id"],
            "object_name": dimension["object_name"],
            "rev": dimension["rev"],
        }
    # fact_id 为主键：重算走 upsert，同一事实永远只有一条当前归属行。
    db.table("attribution").upsert(record, pk="fact_id")
    return receipt


def ingest_event(
    db: Database,
    fact_id: str,
    site: str,
    event_time: str,
    detail: Optional[str] = None,
    *,
    at: Optional[str] = None,
) -> dict[str, Any]:
    """日常入仓一条事件：写事实 + 即时归属，返回日常回单。

    回单包含 ``fact_id``（事实 ID）、``dim_id``/``object_name``（实际使用的
    归属）与 ``pending``（是否待补维度）。
    """
    stamped_at = at or now_iso()
    with db.atomic():
        db.table("fact").insert(
            {
                "fact_id": fact_id,
                "site": site,
                "event_time": event_time,
                "detail": detail,
                "frozen_report_version": None,
                "created_at": stamped_at,
            }
        )
        receipt = _attribute_one(db, fact_id, site, event_time, stamped_at)
        receipt["frozen_report_version"] = None
    return receipt


def recompute_site(
    db: Database, site: str, *, at: Optional[str] = None
) -> list[dict[str, Any]]:
    """按站点批处理重算该站全部事实的当前归属，返回每条事实的回单。

    这是夜间重算工作流的站点批次入口；批次内每条事实仍调用统一的
    :func:`resolve_dimension`，与日常逐行入仓使用同一份维度查询。
    """
    stamped_at = at or now_iso()
    facts = list(
        db.query(
            "SELECT fact_id, site, event_time FROM fact "
            "WHERE site = ? ORDER BY event_time, fact_id",
            (site,),
        )
    )
    receipts: list[dict[str, Any]] = []
    with db.atomic():
        for fact in facts:
            receipts.append(
                _attribute_one(
                    db,
                    fact["fact_id"],
                    fact["site"],
                    fact["event_time"],
                    stamped_at,
                )
            )
    return receipts


def recompute_all(
    db: Database, *, at: Optional[str] = None
) -> dict[str, list[dict[str, Any]]]:
    """对所有出现过事实的站点逐站批处理重算，返回 ``站点 -> 回单列表``。"""
    sites = [
        row["site"]
        for row in db.query("SELECT DISTINCT site FROM fact ORDER BY site")
    ]
    return {site: recompute_site(db, site, at=at) for site in sites}


def attribution_rows(db: Database) -> list[dict[str, Any]]:
    """当前归属表的全部行（按事实 ID 排序）。"""
    return list(
        db.query("SELECT * FROM attribution ORDER BY fact_id")
    )


def attribution_count(db: Database) -> int:
    return db.execute("SELECT COUNT(*) FROM attribution").fetchone()[0]


def report_attribution_count(db: Database) -> int:
    return db.execute("SELECT COUNT(*) FROM report_attribution").fetchone()[0]


def dimension_count(db: Database) -> int:
    return db.execute("SELECT COUNT(*) FROM dim_segment").fetchone()[0]


def get_report_book(
    db: Database, report_version: str
) -> list[dict[str, Any]]:
    """读取某版报表冻结的归属书（首报书/夜间复核版都走这里）。"""
    return list(
        db.query(
            """
            SELECT ra.report_version,
                   ra.fact_id,
                   ra.dim_id,
                   ra.object_name,
                   ra.adopted_at,
                   f.site,
                   f.event_time
            FROM report_attribution AS ra
            JOIN fact AS f ON f.fact_id = ra.fact_id
            WHERE ra.report_version = ?
            ORDER BY f.event_time, ra.fact_id
            """,
            (report_version,),
        )
    )


def issue_report(
    db: Database,
    report_version: str,
    kind: str,
    *,
    issued_at: Optional[str] = None,
    title: Optional[str] = None,
) -> list[dict[str, Any]]:
    """签发一版报表并冻结当前已匹配的归属。

    冻结快照与报表头都使用 ``INSERT ... ON CONFLICT DO NOTHING``：同一版次
    重复签发不会改写已冻结内容，保证“已签发报表仍能读原来采用的对象”。
    事实首次被冻结时盖上 ``frozen_report_version``；之后进入新版报表不覆盖
    它的首冻版次。返回该版报表的冻结归属书。
    """
    issued_at = issued_at or now_iso()
    with db.atomic():
        db.execute(
            """
            INSERT INTO report (report_version, kind, issued_at, title)
            VALUES (:rv, :kind, :at, :title)
            ON CONFLICT(report_version) DO NOTHING
            """,
            {"rv": report_version, "kind": kind, "at": issued_at, "title": title},
        )
        matched = list(
            db.query(
                "SELECT fact_id, dim_id, object_name "
                "FROM attribution WHERE status = 'matched' ORDER BY fact_id"
            )
        )
        for row in matched:
            db.execute(
                """
                INSERT INTO report_attribution
                    (report_version, fact_id, dim_id, object_name, adopted_at)
                VALUES (:rv, :fid, :did, :name, :at)
                ON CONFLICT(report_version, fact_id) DO NOTHING
                """,
                {
                    "rv": report_version,
                    "fid": row["fact_id"],
                    "did": row["dim_id"],
                    "name": row["object_name"],
                    "at": issued_at,
                },
            )
            db.execute(
                "UPDATE fact SET frozen_report_version = ? "
                "WHERE fact_id = ? AND frozen_report_version IS NULL",
                (report_version, row["fact_id"]),
            )
    return get_report_book(db, report_version)


def night_review(
    db: Database, first_report_version: str = "R1"
) -> list[dict[str, Any]]:
    """夜间复核：先按站点重算当前归属，再把首报书冻结值与当前值逐项对照。"""
    recompute_all(db)
    first_book = {
        row["fact_id"]: row for row in get_report_book(db, first_report_version)
    }
    current = {row["fact_id"]: row for row in attribution_rows(db)}
    review: list[dict[str, Any]] = []
    for fact in db.query(
        "SELECT fact_id, site, event_time FROM fact ORDER BY event_time, fact_id"
    ):
        first = first_book.get(fact["fact_id"])
        cur = current.get(fact["fact_id"])
        review.append(
            {
                "fact_id": fact["fact_id"],
                "site": fact["site"],
                "event_time": fact["event_time"],
                "first_report_version": first["report_version"] if first else None,
                "first_dim_id": first["dim_id"] if first else None,
                "first_object_name": first["object_name"] if first else None,
                "first_book_present": first is not None,
                "current_status": cur["status"] if cur else "pending",
                "current_dim_id": cur["dim_id"] if cur else None,
                "current_object_name": cur["object_name"] if cur else None,
                "changed": bool(
                    first is not None and cur is not None
                    and first["dim_id"] != cur["dim_id"]
                ),
            }
        )
    return review
