"""Offline fascicle collection: parse pages, classify responses, plan recovery.

The states this module keeps distinct:

``PARSE_WARNING_WITH_LINK``
    The page is malformed enough that html5lib emits a warning, but a real
    fascicle link is still present.  This is not a collection failure.

``HTTP_200_PLACEHOLDER``
    The request returned HTTP 200, but the body is a "still being made"
    placeholder (``<title>制单中</title>``).  HTTP status alone must not be
    treated as success, and the placeholder must not be treated as a valid
    empty part.

``VALID_EMPTY_PART``
    The body is a real part document whose ``data-total`` is 0.  This is a
    successful, complete result for the part it declares.

``PENDING_VERIFICATION``
    A response may be a perfectly valid part, yet declare only B while the
    requested target is C.  Coverage is decided by the books the response
    actually declares, never by the URL that was requested.
"""

from __future__ import absolute_import, division, unicode_literals

from .collector import Collector, collect, plan_recovery  # noqa: F401
from .model import (  # noqa: F401
    CONFIRMED,
    PART,
    PENDING_FETCH,
    PENDING_VERIFICATION,
    BookPart,
    classify_response,
    is_placeholder,
    parse_part,
    scan_page,
)
from .transport import Response, ReplayTransport, make_response  # noqa: F401
