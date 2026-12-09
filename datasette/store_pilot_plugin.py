"""Datasette plugin exposing the store-pilot main result over HTTP.

Routes (all under the reserved ``/-/`` namespace so they never shadow data
tables):

* ``/-/store-pilot/``                  HTML main result page
* ``/-/store-pilot/analyze``          full JSON main result
* ``/-/store-pilot/pairs``             per-pair effective results
* ``/-/store-pilot/tickets``           ticket registry (legal allocations/chances)
* ``/-/store-pilot/versions``          trial versions
* ``/-/store-pilot/windows``           observation windows
* ``/-/store-pilot/health``            plugin/database discovery

A second ``/-/pilot/...`` prefix is registered as an alias. The plugin only
registers routes; the standalone ``store-pilot`` console script owns CLI
commands so Datasette's exact ``--help`` command set is unchanged.
"""

from __future__ import annotations

import os
from typing import Optional

import anyio

from datasette import hookimpl
from datasette.utils.asgi import Response

from .store_pilot.engine import (
    AnalysisError,
    analyze_window,
    ticket_registry as list_ticket_registry,
    list_versions,
    list_windows,
)
from .store_pilot.html import render_overview_html
from .store_pilot.storage import detect_pilot_database


class PilotRouteError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _candidate_databases(datasette):
    for name, database in datasette.databases.items():
        if name.startswith("_"):
            continue
        path = getattr(database, "path", None)
        if path and isinstance(path, str) and os.path.isfile(path):
            yield name, path


def _resolve_database(datasette, requested: Optional[str]):
    if requested:
        database = datasette.databases.get(requested)
        if database is None:
            raise PilotRouteError(404, f"Datasette 未挂载数据库：{requested}")
        path = getattr(database, "path", None)
        if not path or not os.path.isfile(path):
            raise PilotRouteError(400, f"数据库 {requested} 不是文件型试点库")
        if not detect_pilot_database(path):
            raise PilotRouteError(400, f"数据库 {requested} 缺少 pilot_* 试点表")
        return requested, path

    candidates = list(_candidate_databases(datasette))
    for name, path in candidates:
        if name == "store_pilot" and detect_pilot_database(path):
            return name, path
    for name, path in candidates:
        if detect_pilot_database(path):
            return name, path
    raise PilotRouteError(
        404,
        "未发现门店试点数据库；请先运行 `store-pilot demo store_pilot.db` 建库，"
        "或在请求中用 db= 指定已挂载的试点库。",
    )


def _error_response(error: PilotRouteError, want_html: bool) -> Response:
    if want_html:
        body = (
            "<!doctype html><html lang='zh-CN'><meta charset='utf-8'>"
            f"<title>门店试点分析</title><body style='font-family:sans-serif;padding:40px'>"
            f"<h1>无法显示门店试点主结果</h1><p>{error.message}</p>"
            "<p><a href='/'>返回 Datasette 首页</a></p></body></html>"
        )
        return Response.html(body, status=error.status)
    return Response.json({"ok": False, "error": error.message}, status=error.status)


async def _run_sync(function, *args):
    return await anyio.to_thread.run_sync(lambda: function(*args))


async def _dispatch(request, datasette, resource: Optional[str], html_default: bool):
    allowed_resources = {
        None,
        "overview",
        "analyze",
        "pairs",
        "tickets",
        "versions",
        "windows",
        "health",
    }
    if resource not in allowed_resources:
        return Response.json(
            {"ok": False, "error": f"未知的 store-pilot 资源：{resource}"}, status=404
        )
    try:
        db_name, db_path = await _run_sync(
            _resolve_database, datasette, request.args.get("db")
        )
    except PilotRouteError as error:
        return _error_response(error, html_default and resource in (None, "overview"))

    version_id = request.args.get("version") or request.args.get("version_id")
    window_id = request.args.get("window") or request.args.get("window_id")
    want_json = request.args.get("format") == "json" or resource in (
        "analyze",
        "pairs",
        "tickets",
        "versions",
        "windows",
        "health",
    )

    try:
        if resource == "health":
            discovered = []
            for name, path in _candidate_databases(datasette):
                if detect_pilot_database(path):
                    discovered.append({"name": name, "path": path})
            return Response.json(
                {"ok": True, "plugin": "store-pilot", "databases": discovered}
            )

        if resource == "versions":
            rows = await _run_sync(list_versions, db_path)
            return Response.json({"ok": True, "database": db_name, "versions": rows})

        if resource == "windows":
            rows = await _run_sync(list_windows, db_path)
            return Response.json({"ok": True, "database": db_name, "windows": rows})

        if resource == "tickets":
            rows = await _run_sync(list_ticket_registry, db_path)
            return Response.json(
                {"ok": True, "database": db_name, "ticket_registry": rows}
            )

        result = await _run_sync(analyze_window, db_path, window_id, version_id)

        if resource == "pairs":
            return Response.json(
                {
                    "ok": True,
                    "database": db_name,
                    "version": result["version"],
                    "window": result["window"],
                    "counts": result["counts"],
                    "pairs": result["pairs"],
                    "excluded_pairs": result["excluded_pairs"],
                }
            )

        if resource in (None, "overview") and not want_json:
            return Response.html(render_overview_html(result, db_name=db_name))

        return Response.json({"ok": True, "database": db_name, **result})

    except AnalysisError as error:
        return _error_response(
            PilotRouteError(422, str(error)),
            html_default and resource in (None, "overview"),
        )
    except Exception as error:  # pragma: no cover - defensive API boundary
        return Response.json(
            {"ok": False, "error": f"{type(error).__name__}: {error}"}, status=500
        )


@hookimpl
def register_routes():
    async def pilot_root(request, datasette):
        return await _dispatch(request, datasette, None, True)

    async def pilot_resource(request, datasette):
        return await _dispatch(
            request, datasette, request.url_vars.get("resource"), True
        )

    routes = [
        (r"^/-/store-pilot/?$", pilot_root),
        (r"^/-/store-pilot/(?P<resource>[a-z-]+)/?$", pilot_resource),
        (r"^/-/pilot/?$", pilot_root),
        (r"^/-/pilot/(?P<resource>[a-z-]+)/?$", pilot_resource),
    ]
    return routes
