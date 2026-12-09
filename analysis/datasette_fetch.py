#!/usr/bin/env python3
"""Fetch the FULL contents of a Datasette table via pagination or CSV export.

The whole point: the number of rows shown on one Datasette page (the
``_size`` setting, and the old report's page-size change) must never change
the recomputation universe.  This module follows ``_next`` cursors until the
table is exhausted and also pulls the CSV export as an independent channel.

Works against a real ``http://127.0.0.1:<port>`` Datasette or an in-process
ASGI app (used by the local self-check so no network port is required).
"""

from __future__ import annotations

import csv
import io
import json
from typing import Any

import httpx


def _client(target: str | Any) -> httpx.AsyncClient:
    if isinstance(target, str):
        return httpx.AsyncClient(base_url=target.rstrip("/"), timeout=30)
    transport = httpx.ASGITransport(app=target)
    return httpx.AsyncClient(transport=transport, base_url="http://datasette.local", timeout=30)


async def fetch_table_json(target: str | Any, database: str, table: str,
                          page_size: int = 100, max_pages: int = 100000,
                          extra_params: dict[str, Any] | None = None
                          ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (all_rows, page_trace) following Datasette ``_next`` cursors."""
    rows: list[dict[str, Any]] = []
    trace: list[dict[str, Any]] = []
    params: dict[str, Any] = {"_size": page_size}
    if extra_params:
        params.update(extra_params)
    path = f"/{database}/{table}.json"
    async with _client(target) as client:
        for page in range(max_pages):
            resp = await client.get(path, params=params)
            resp.raise_for_status()
            payload = resp.json()
            page_rows = payload.get("rows", [])
            columns = payload.get("columns", [])
            for raw in page_rows:
                if isinstance(raw, dict):
                    rows.append(dict(raw))
                else:
                    rows.append(dict(zip(columns, raw)))
            trace.append({
                "page": page + 1,
                "url": str(resp.request.url),
                "rows_on_page": len(page_rows),
                "next": payload.get("next"),
                "ok": payload.get("ok"),
            })
            nxt = payload.get("next")
            if not nxt:
                break
            # Datasette returns the opaque cursor as `next`; pass it as _next.
            params = {"_size": page_size, "_next": nxt}
            if extra_params:
                params.update({k: v for k, v in extra_params.items() if k != "_size"})
        else:
            raise RuntimeError(f"pagination did not terminate after {max_pages} pages")
    return rows, trace


async def fetch_table_csv(target: str | Any, database: str, table: str,
                          extra_params: dict[str, Any] | None = None
                          ) -> list[dict[str, str]]:
    """Independent channel: Datasette's CSV export of the whole table."""
    params = {"_size": "max"}
    if extra_params:
        params.update(extra_params)
    path = f"/{database}/{table}.csv"
    async with _client(target) as client:
        resp = await client.get(path, params=params)
        resp.raise_for_status()
        text = resp.text
    reader = csv.DictReader(io.StringIO(text))
    return list(reader)
