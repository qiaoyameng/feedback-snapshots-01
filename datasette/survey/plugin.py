"""Datasette plugin exposing the versioned regional survey board.

Routes (all reads pin a ``release_id``; the ``latest`` alias resolves once per
request and every payload echoes the concrete release)::

    GET /-/survey                         HTML board: releases + latest summary
    GET /-/survey.json                    JSON index of releases
    GET /-/survey/releases.json           JSON release list
    GET /-/survey/releases/<rid>          HTML release / region summary
    GET /-/survey/releases/<rid>.json     Full frozen release report
    GET /-/survey/releases/<rid>/regions.json
    GET /-/survey/releases/<rid>/report.csv
    GET /-/survey/releases/<rid>/observations.csv
    GET /-/survey/releases/<rid>/regions/<region>
    GET /-/survey/releases/<rid>/regions/<region>.json
    GET /-/survey/releases/<rid>/regions/<region>/observations[.json|.csv]

The service is taken from ``datasette._gsb_survey_service`` when a test or host
injects one; otherwise ``DATASETTE_SURVEY_DB`` is used; otherwise a file-backed
Datasette database that already contains the survey tables is discovered;
finally an empty in-memory store backs the empty-state page.
"""

from __future__ import annotations

import os
import urllib.parse
from typing import Any

from datasette import hookimpl
from datasette.utils import request_wants_json
from datasette.utils.asgi import Response

from .service import SurveyNotFound, SurveyService
from .store import SurveyStore, database_contains_survey_tables

SERVICE_ATTR = "_gsb_survey_service"
BOARD_PATH = "/-/survey"


def get_survey_service(datasette: Any) -> SurveyService:
    injected = getattr(datasette, SERVICE_ATTR, None)
    if isinstance(injected, SurveyService):
        return injected

    path = os.environ.get("DATASETTE_SURVEY_DB") or None
    if path is None:
        for database in getattr(datasette, "databases", {}).values():
            candidate = getattr(database, "path", None)
            if candidate and candidate != ":memory:" and database_contains_survey_tables(candidate):
                path = candidate
                break

    if path:
        service = SurveyService(SurveyStore(path))
    else:
        service = SurveyService.in_memory()
    setattr(datasette, SERVICE_ATTR, service)
    return service


def _int_arg(request: Any, name: str, default: int, minimum: int = 1, maximum: int = 200) -> int:
    raw = request.args.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, value))


def _json_error(message: str, status: int = 404) -> Response:
    return Response.json({"ok": False, "error": message}, status=status)


def _board_url(datasette: Any, path: str, **query: Any) -> str:
    url = datasette.urls.path(path)
    if query:
        url = f"{url}?{urllib.parse.urlencode({key: value for key, value in query.items() if value is not None})}"
    return url


async def _render(datasette: Any, template: str, context: dict[str, Any], request: Any) -> Response:
    html = await datasette.render_template(
        f"survey/{template}", context, request=request, view_name="survey"
    )
    return Response.html(html)


def _region_links(datasette: Any, release_id: str, region_id: str, fmt: str | None = None) -> dict[str, str]:
    suffix = f".{fmt}" if fmt else ""
    base = f"{BOARD_PATH}/releases/{release_id}/regions/{region_id}"
    return {
        "page": datasette.urls.path(base + suffix),
        "json": datasette.urls.path(base + ".json"),
        "observations_json": datasette.urls.path(base + "/observations.json"),
        "observations_csv": datasette.urls.path(base + "/observations.csv"),
    }


# --------------------------------------------------------------------- views


async def survey_index(request: Any, datasette: Any) -> Response:
    service = get_survey_service(datasette)
    as_json = request.url_vars.get("format") == "json" or request_wants_json(request)
    try:
        releases = service.list_releases()
    except Exception as exc:  # pragma: no cover - defensive empty state
        return _json_error(f"survey store unavailable: {exc}", status=500)

    if as_json:
        latest = None
        if releases:
            latest = service.get_release(releases[-1]["release_id"])
        return Response.json({"ok": True, "releases": releases, "latest": latest})

    latest_report = None
    if releases:
        latest_report = service.get_release(releases[-1]["release_id"])
    context = {
        "survey_title": "地区调查覆盖率与加权分位看板",
        "releases": releases,
        "latest": latest_report,
        "board_path": datasette.urls.path(BOARD_PATH),
        "releases_json_url": datasette.urls.path(f"{BOARD_PATH}/releases.json"),
    }
    return await _render(datasette, "index.html", context, request)


async def survey_releases(request: Any, datasette: Any) -> Response:
    service = get_survey_service(datasette)
    period = request.args.get("period") or None
    releases = service.list_releases(period)
    return Response.json({"ok": True, "releases": releases})


async def survey_release(request: Any, datasette: Any) -> Response:
    service = get_survey_service(datasette)
    release_id = request.url_vars["release_id"]
    as_json = request.url_vars.get("format") == "json" or request_wants_json(request)
    try:
        report = service.get_release(release_id)
    except SurveyNotFound as exc:
        return _json_error(str(exc))

    if as_json:
        return Response.json({"ok": True, "release": report})

    releases = service.list_releases(report.get("period_id"))
    region_rows = []
    for region_id in report["region_order"]:
        region = report["regions"][region_id]
        region_rows.append(
            {
                "region_id": region_id,
                "region": region,
                "links": _region_links(datasette, release_id, region_id),
            }
        )
    context = {
        "survey_title": f"签发版 {report.get('label') or release_id}",
        "report": report,
        "release_id": release_id,
        "releases": releases,
        "region_rows": region_rows,
        "board_path": datasette.urls.path(BOARD_PATH),
        "report_json_url": datasette.urls.path(f"{BOARD_PATH}/releases/{release_id}.json"),
        "summary_csv_url": datasette.urls.path(f"{BOARD_PATH}/releases/{release_id}/report.csv"),
        "observations_csv_url": datasette.urls.path(
            f"{BOARD_PATH}/releases/{release_id}/observations.csv"
        ),
    }
    return await _render(datasette, "release.html", context, request)


async def survey_regions_json(request: Any, datasette: Any) -> Response:
    service = get_survey_service(datasette)
    release_id = request.url_vars["release_id"]
    try:
        report = service.get_release(release_id)
    except SurveyNotFound as exc:
        return _json_error(str(exc))
    return Response.json(
        {"ok": True, "release_id": release_id, "version": report.get("version"), "regions": report["regions"]}
    )


async def survey_summary_csv(request: Any, datasette: Any) -> Response:
    service = get_survey_service(datasette)
    release_id = request.url_vars["release_id"]
    try:
        csv_text = service.export_summary_csv(release_id)
    except SurveyNotFound as exc:
        return _json_error(str(exc))
    filename = f"survey-{release_id}-region-summary.csv"
    return Response.text(
        csv_text,
        headers={
            "Content-Type": "text/csv; charset=utf-8",
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )


async def survey_release_observations_csv(request: Any, datasette: Any) -> Response:
    service = get_survey_service(datasette)
    release_id = request.url_vars["release_id"]
    try:
        csv_text = service.export_observations_csv(release_id)
    except SurveyNotFound as exc:
        return _json_error(str(exc))
    filename = f"survey-{release_id}-observations.csv"
    return Response.text(
        csv_text,
        headers={
            "Content-Type": "text/csv; charset=utf-8",
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )


async def survey_region(request: Any, datasette: Any) -> Response:
    service = get_survey_service(datasette)
    release_id = request.url_vars["release_id"]
    region_id = request.url_vars["region_id"]
    page = _int_arg(request, "page", 1)
    page_size = _int_arg(request, "page_size", 10)
    status_filter = request.args.get("status") or None

    try:
        bundle = service.region_report(release_id, region_id)
        page_data = service.observations_page(
            release_id, region_id, page=page, page_size=page_size, status=status_filter
        )
    except SurveyNotFound as exc:
        return _json_error(str(exc))

    as_json = request.url_vars.get("format") == "json" or request_wants_json(request)
    if as_json:
        return Response.json(
            {"ok": True, **bundle, "observations": page_data}
        )

    region = bundle["region"]
    query_base: dict[str, Any] = {"page_size": page_size}
    if status_filter:
        query_base["status"] = status_filter

    def page_url(page_number: int) -> str:
        query = dict(query_base)
        query["page"] = page_number
        return _board_url(
            datasette,
            f"{BOARD_PATH}/releases/{release_id}/regions/{region_id}",
            **query,
        )

    context = {
        "survey_title": f"{region['region_label']} · {bundle.get('label') or release_id}",
        "bundle": bundle,
        "region": region,
        "release_id": release_id,
        "region_id": region_id,
        "page_data": page_data,
        "page_size": page_size,
        "status_filter": status_filter,
        "page_url": page_url,
        "links": _region_links(datasette, release_id, region_id),
        "release_url": datasette.urls.path(f"{BOARD_PATH}/releases/{release_id}"),
        "board_path": datasette.urls.path(BOARD_PATH),
        "pagination_pages": _pagination_window(page_data["page"], page_data["total_pages"]),
    }
    return await _render(datasette, "region.html", context, request)


async def survey_region_observations(request: Any, datasette: Any) -> Response:
    service = get_survey_service(datasette)
    release_id = request.url_vars["release_id"]
    region_id = request.url_vars["region_id"]
    export_format = request.url_vars.get("format")
    page = _int_arg(request, "page", 1)
    page_size = _int_arg(request, "page_size", 10)
    status_filter = request.args.get("status") or None

    try:
        if export_format == "csv":
            csv_text = service.export_observations_csv(release_id, region_id)
            filename = f"survey-{release_id}-{region_id}-observations.csv"
            return Response.text(
                csv_text,
                headers={
                    "Content-Type": "text/csv; charset=utf-8",
                    "Content-Disposition": f'attachment; filename="{filename}"',
                },
            )
        page_data = service.observations_page(
            release_id, region_id, page=page, page_size=page_size, status=status_filter
        )
    except SurveyNotFound as exc:
        return _json_error(str(exc))

    page_data["page_url"] = _board_url(
        datasette,
        f"{BOARD_PATH}/releases/{release_id}/regions/{region_id}/observations.json",
        page=page_data["page"] + 1 if page_data["next_page"] else None,
        page_size=page_size,
        status=status_filter,
    )
    return Response.json(page_data)


def _pagination_window(current: int, total_pages: int, radius: int = 2) -> list[int | str]:
    start = max(1, current - radius)
    end = min(total_pages, current + radius)
    pages: list[int | str] = []
    if start > 1:
        pages.append(1)
        if start > 2:
            pages.append("…")
    for number in range(start, end + 1):
        pages.append(number)
    if end < total_pages:
        if end < total_pages - 1:
            pages.append("…")
        pages.append(total_pages)
    return pages


@hookimpl
def register_routes(datasette: Any) -> list[tuple[str, Any]]:
    return [
        (rf"{BOARD_PATH}/releases/(?P<release_id>[^/]+)/regions/(?P<region_id>[^/]+)/observations(\.(?P<format>json|csv))?$",
         survey_region_observations),
        (rf"{BOARD_PATH}/releases/(?P<release_id>[^/.]+)/regions/(?P<region_id>[^/.]+)(\.(?P<format>json))?$",
         survey_region),
        (rf"{BOARD_PATH}/releases/(?P<release_id>[^/]+)/regions\.json$",
         survey_regions_json),
        (rf"{BOARD_PATH}/releases/(?P<release_id>[^/]+)/report\.csv$",
         survey_summary_csv),
        (rf"{BOARD_PATH}/releases/(?P<release_id>[^/]+)/observations\.csv$",
         survey_release_observations_csv),
        (rf"{BOARD_PATH}/releases/(?P<release_id>[^/.]+)(\.(?P<format>json))?$",
         survey_release),
        (rf"{BOARD_PATH}/releases\.json$", survey_releases),
        (rf"{BOARD_PATH}(?:\.(?P<format>json))?$", survey_index),
    ]


@hookimpl
def menu_links(datasette: Any, actor: Any, request: Any) -> list[dict[str, str]]:
    return [{"href": datasette.urls.path(BOARD_PATH), "label": "地区调查看板"}]
