from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING

from parsel.catalog.model import FetchOutcome, IncompleteListError, RequestTicket
from parsel.catalog.parsing import build_selector

if TYPE_CHECKING:
    from parsel.catalog.store import CatalogStore


class AcceptanceError(RuntimeError):
    """A local acceptance check failed."""


def accept_response(
    store: CatalogStore,
    ticket_id: str,
    body: bytes,
    *,
    status: int = 200,
    content_type: str | None = None,
) -> dict:
    """Local request-receiving entry point.

    Validates that the ticket exists and is still open, then ingests the
    response exactly as a live fetch would.
    """
    row = store.get_ticket(ticket_id)
    if row is None:
        raise AcceptanceError(f"unknown ticket {ticket_id}")
    if row["status"] != "issued":
        raise AcceptanceError(
            f"ticket {ticket_id} is already {row['status']}; "
            "issue a retry ticket for another attempt"
        )
    ticket = RequestTicket(
        ticket_id=row["ticket_id"],
        catalog=row["catalog"],
        issue=row["issue"],
        branch_id=row["branch_id"],
        request_key=row["request_key"],
        url=row["url"],
        params=json.loads(row["params_json"]),
        attempt=row["attempt"],
        kind=row["kind"],
    )
    page = store.save_response(
        ticket,
        FetchOutcome(ok=True, body=body, status=status, content_type=content_type),
    )
    return {
        "ok": True,
        "ticket_id": ticket_id,
        "request_key": page.request_key,
        "body_hash": page.body_hash,
        "raw_path": page.raw_path,
        "contexts": store.contexts_for(page.request_key),
    }


def accept_manifest(store: CatalogStore, catalog: str, issue: str) -> dict:
    """Publish and then re-verify the completed list from disk."""
    try:
        manifest = store.publish(catalog, issue)
    except IncompleteListError as exc:
        return {
            "ok": False,
            "catalog": catalog,
            "issue": issue,
            "gaps": [gap.__dict__ for gap in exc.gaps],
        }
    stored = store.published(catalog, issue)
    path = Path(stored["path"])
    payload = json.loads(path.read_text(encoding="utf-8"))
    recomputed = hashlib.sha256(
        "\n".join(payload["record_ids"]).encode("utf-8")
    ).hexdigest()
    checks = {
        "manifest_exists": path.exists(),
        "digest_matches": recomputed == payload["records_sha256"],
        "all_branches_terminated": all(
            branch["status"] == "terminated" for branch in payload["branches"]
        ),
        "archive_ok": store.verify()["ok"],
    }
    return {
        "ok": all(checks.values()),
        "catalog": catalog,
        "issue": issue,
        "manifest_path": str(path),
        "record_count": manifest.record_count,
        "records_sha256": manifest.records_sha256,
        "checks": checks,
    }


def verify_provenance(store: CatalogStore, record_id: str) -> dict:
    """Trace one product record back to its stored original page."""
    row = store.conn.execute(
        "SELECT * FROM records WHERE record_id=?", (record_id,)
    ).fetchone()
    if row is None:
        raise AcceptanceError(f"unknown record {record_id}")
    raw_path = Path(row["raw_path"])
    body = raw_path.read_bytes()
    body_hash = hashlib.sha256(body).hexdigest()
    rule = json.loads(row["rule_json"])
    visit = store.conn.execute(
        "SELECT request_key FROM visits WHERE catalog=? AND issue=? "
        "AND branch_id=? AND body_hash=?",
        (row["catalog"], row["issue"], row["branch_id"], row["page_hash"]),
    ).fetchone()
    response = store.get_response(visit["request_key"]) if visit is not None else None
    content_type = response["content_type"] if response is not None else None
    selector = build_selector(body, content_type, row["url"])
    nodes = selector.xpath(rule["product_xpath"])
    re_extractable = 1 <= row["position"] <= len(nodes)
    node_text = nodes[row["position"] - 1].get() if re_extractable else None
    return {
        "ok": body_hash == row["page_hash"] and re_extractable,
        "record_id": record_id,
        "catalog": row["catalog"],
        "issue": row["issue"],
        "branch_id": row["branch_id"],
        "sku": row["sku"],
        "fields": json.loads(row["fields_json"]),
        "source_url": row["url"],
        "raw_path": str(raw_path),
        "raw_sha256": body_hash,
        "stored_hash_matches": body_hash == row["page_hash"],
        "rule": rule,
        "content_type": content_type,
        "received_at": response["received_at"] if response is not None else None,
        "re_extractable_at_position": re_extractable,
        "node_preview": (node_text or "")[:200],
    }
