# Copyright 2010-2025 Kurt McKee <contactme@kurtmckee.org>
# Copyright 2002-2008 Mark Pilgrim
# All rights reserved.
#
# This file is a part of feedparser.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# * Redistributions of source code must retain the above copyright notice,
#   this list of conditions and the following disclaimer.
# * Redistributions in binary form must reproduce the above copyright notice,
#   this list of conditions and the following disclaimer in the documentation
#   and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS 'AS IS'
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT OWNER OR CONTRIBUTORS BE
# LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
# CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
# SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
# INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
# CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

from __future__ import annotations

import datetime
import typing
import urllib.parse

import requests

from .datetimes import _parse_date

# HTTP "Accept" header to send to servers when downloading feeds.
ACCEPT_HEADER: str = (
    "application/atom+xml"
    ",application/rdf+xml"
    ",application/rss+xml"
    ",application/x-netcdf"
    ",application/xml"
    ";q=0.9,text/xml"
    ";q=0.2,*/*"
    ";q=0.1"
)

# Redirects are followed manually so that conditional request headers are only
# sent to the URL they were originally created for.
_REDIRECT_STATUS_CODES = {300, 301, 302, 303, 307, 308}
_MAX_REDIRECTS = 30

_HTTP_DATE_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_HTTP_DATE_MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


def _format_http_date(value: typing.Any) -> str | None:
    """Format an HTTP-date value in an RFC 1123-compliant timestamp."""

    if not value:
        return None

    if isinstance(value, bytes):
        value = value.decode("utf-8", "ignore")
    if isinstance(value, str):
        parsed = _parse_date(value)
        if parsed is None:
            return None
        value = parsed
    elif isinstance(value, datetime.datetime):
        value = value.utctimetuple()

    try:
        return "%s, %02d %s %04d %02d:%02d:%02d GMT" % (
            _HTTP_DATE_WEEKDAYS[value[6]],
            value[2],
            _HTTP_DATE_MONTHS[value[1] - 1],
            value[0],
            value[3],
            value[4],
            value[5],
        )
    except (IndexError, TypeError, ValueError):
        return None


def _build_conditional_headers(
    etag: str | bytes | None,
    modified: typing.Any,
) -> dict[str, str]:
    headers = {}
    if etag:
        if isinstance(etag, bytes):
            etag = etag.decode("utf-8", "ignore")
        if etag:
            headers["If-None-Match"] = etag
    if modified:
        formatted = _format_http_date(modified)
        if formatted:
            headers["If-Modified-Since"] = formatted
    return headers


def get(
    url: str,
    result: dict[str, typing.Any],
    etag: str | bytes | None = None,
    modified: typing.Any = None,
) -> bytes:
    conditional_headers = _build_conditional_headers(etag, modified)
    redirect_chain: list[dict[str, typing.Any]] = []
    current_url = url

    for redirect_count in range(_MAX_REDIRECTS + 1):
        request_headers = {"Accept": ACCEPT_HEADER}
        # A redirect points at a different resource. The caller's saved
        # representation and its validators belong to the original URL,
        # so they must not be replayed to an unverified redirect target.
        if redirect_count == 0:
            request_headers.update(conditional_headers)

        try:
            response = requests.get(
                current_url,
                headers=request_headers,
                timeout=10,
                allow_redirects=False,
            )
        except requests.RequestException as exception:
            result["bozo"] = True
            result["bozo_exception"] = exception
            return b""

        hop = {
            "url": response.url,
            "status": response.status_code,
            "headers": {k.lower(): v for k, v in response.headers.items()},
        }
        redirect_chain.append(hop)

        location = response.headers.get("location")
        if response.status_code in _REDIRECT_STATUS_CODES and location:
            current_url = urllib.parse.urljoin(current_url, location)
            continue

        break
    else:
        result["bozo"] = True
        result["bozo_exception"] = requests.TooManyRedirects(
            f"Exceeded {_MAX_REDIRECTS} redirects."
        )
        return b""
    # Lowercase the HTTP header keys for comparisons per RFC 2616.
    result["headers"] = hop["headers"]

    # Save HTTP headers from the final response only.
    if result["headers"].get("etag"):
        result["etag"] = result["headers"]["etag"]
    if result["headers"].get("last-modified"):
        modified = result["headers"]["last-modified"]
        result["modified"] = modified
        result["modified_parsed"] = _parse_date(modified)

    result["href"] = hop["url"]
    # ``status`` reflects the status of the request to the address that the
    # caller supplied, so a redirect remains observable. The final status is
    # available separately (and, for redirects, in ``redirect_chain``).
    result["status"] = redirect_chain[0]["status"]
    result["final_status"] = hop["status"]
    if len(redirect_chain) > 1:
        result["redirect_chain"] = redirect_chain

    # Stop processing if the server sent HTTP 304 Not Modified.
    if response.status_code == 304:
        result["version"] = ""
        result["debug_message"] = (
            "The feed has not changed since you last checked, "
            "so the server sent no data.  This is a feature, not a bug!"
        )
        return b""

    return response.content
