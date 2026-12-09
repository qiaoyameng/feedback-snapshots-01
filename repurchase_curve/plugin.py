"""
Datasette plugin exposing the new-customer repurchase curve.

All read routes pin an explicit ``?version=`` so that a midday data update
(a newly signed version) never changes a page that is already open, the
next-page links it emitted, or its CSV export: requests without a version
are redirected to the latest version's URL, and every link in a response
carries that same version.
"""

import csv
import io
from urllib.parse import urlencode

from datasette import hookimpl
from datasette.utils.asgi import Response

from . import core


class RepurchasePlugin:
    def __init__(self, database_name):
        self.database_name = database_name

    @hookimpl
    def register_routes(self, datasette):
        async def curve(datasette, request):
            return await self.curve_view(datasette, request)

        async def drilldown(datasette, request):
            return await self.drilldown_view(datasette, request)

        async def drilldown_csv(datasette, request):
            return await self.drilldown_csv_view(datasette, request)

        return [
            (r"^/-/repurchase/curve$", curve),
            (r"^/-/repurchase/drilldown$", drilldown),
            (r"^/-/repurchase/drilldown\.csv$", drilldown_csv),
        ]

    def db(self, datasette):
        return datasette.get_database(self.database_name)

    def redirect_to_latest(self, request, latest):
        params = [
            (key, value)
            for key in request.args.keys()
            for value in request.args.getlist(key)
            if key != "version"
        ]
        params.append(("version", str(latest)))
        return Response.redirect("{}?{}".format(request.path, urlencode(params)))

    async def pinned_version_or_redirect(self, datasette, request):
        raw = request.args.get("version")
        if raw is None:
            latest = await core.latest_version_id(self.db(datasette))
            if latest is None:
                raise BadRequest("no versions have been signed yet")
            return None, self.redirect_to_latest(request, latest)
        try:
            return int(raw), None
        except ValueError:
            raise BadRequest("version must be an integer")

    async def curve_view(self, datasette, request):
        try:
            version, redirect = await self.pinned_version_or_redirect(
                datasette, request
            )
        except BadRequest as error:
            return Response.json({"error": str(error)}, status=400)
        if redirect is not None:
            return redirect
        cohort = request.args.get("cohort")
        if not cohort:
            return Response.json({"error": "cohort is required"}, status=400)
        try:
            max_day = int(request.args.get("max_day", "30"))
        except ValueError:
            return Response.json({"error": "max_day must be an integer"}, status=400)
        db = self.db(datasette)
        try:
            result = await core.compute_curve(db, version, cohort, max_day)
        except KeyError as error:
            return Response.json({"error": str(error)}, status=404)
        result["links"] = {
            "drilldown": "/-/repurchase/drilldown?{}".format(
                urlencode({"cohort": cohort, "version": version, "day": 0})
            )
        }
        return Response.json(result)

    async def drilldown_view(self, datasette, request):
        try:
            version, redirect = await self.pinned_version_or_redirect(
                datasette, request
            )
        except BadRequest as error:
            return Response.json({"error": str(error)}, status=400)
        if redirect is not None:
            return redirect
        cohort = request.args.get("cohort")
        if not cohort:
            return Response.json({"error": "cohort is required"}, status=400)
        try:
            day = int(request.args.get("day", "0"))
            limit = min(int(request.args.get("limit", "100")), 1000)
        except ValueError:
            return Response.json(
                {"error": "day and limit must be integers"}, status=400
            )
        after = request.args.get("after")
        db = self.db(datasette)
        try:
            result = await core.drill_down(
                db, version, cohort, day, after=after, limit=limit
            )
        except KeyError as error:
            return Response.json({"error": str(error)}, status=404)
        base_params = {"cohort": cohort, "day": day, "version": version}
        links = {
            "csv": "/-/repurchase/drilldown.csv?{}".format(urlencode(base_params))
        }
        if result["next_cursor"] is not None:
            links["next"] = "/-/repurchase/drilldown?{}".format(
                urlencode({**base_params, "after": result["next_cursor"]})
            )
        result["links"] = links
        return Response.json(result)

    async def drilldown_csv_view(self, datasette, request):
        try:
            version, redirect = await self.pinned_version_or_redirect(
                datasette, request
            )
        except BadRequest as error:
            return Response.json({"error": str(error)}, status=400)
        if redirect is not None:
            return redirect
        cohort = request.args.get("cohort")
        if not cohort:
            return Response.json({"error": "cohort is required"}, status=400)
        try:
            day = int(request.args.get("day", "0"))
        except ValueError:
            return Response.json({"error": "day must be an integer"}, status=400)
        db = self.db(datasette)
        try:
            rows = await core.drill_down_all(db, version, cohort, day)
        except KeyError as error:
            return Response.json({"error": str(error)}, status=404)
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(
            [
                "customer_id",
                "store_id",
                "day0",
                "observed_day_age",
                "first_repurchase_age",
                "status",
                "order_ids",
            ]
        )
        for row in rows:
            writer.writerow(
                [
                    row["customer_id"],
                    row["store_id"],
                    row["day0"],
                    row["observed_day_age"],
                    row["first_repurchase_age"]
                    if row["first_repurchase_age"] is not None
                    else "",
                    row["status"],
                    " ".join(order["order_id"] for order in row["orders"]),
                ]
            )
        return Response(
            buffer.getvalue(),
            content_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": "attachment; filename="
                '"repurchase-{}-day{}-v{}.csv"'.format(cohort, day, version)
            },
        )


class BadRequest(Exception):
    pass
