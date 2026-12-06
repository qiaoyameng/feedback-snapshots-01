"""Self-contained assertions for the loopback audit.

Run: .venv/bin/python -m loopback_audit.self_check
Exits non-zero if any invariant the handover diagnosis relies on breaks.
"""

from __future__ import annotations

from .collector import Collector
from .evidence import (
    GROUND_TRUTH,
    classify_missing,
    compatibility,
    literal_cursor_reconstruction,
    reason,
    scenario_a_receipts,
    scenario_a_requests,
)
from .server import LoopbackServer


def main() -> None:
    server = LoopbackServer()
    opener = server.opener()
    base_url = server.base_url()
    collector = Collector(base_url, opener=opener)

    # Parsel-derived successors, not cursor literals.
    east0 = collector.fetch(base_url + "/east")
    assert east0.successor == "/east/page?cursor=17"
    assert east0.rows == ("SKU-SAME-001",) * 3
    west0 = collector.fetch(base_url + "/west")
    assert west0.successor == "/west/page?cursor=17"
    assert west0.rows == east0.rows  # literally identical product rows
    west17 = collector.fetch_cursor("west", 17)
    assert west17.rows == () and west17.successor == "/west/page?cursor=18"
    west18 = collector.fetch_cursor("west", 18)
    assert west18.successor is None
    east17 = collector.fetch_cursor("east", 17)
    assert east17.successor is None
    assert east17.body_sha1 != west17.body_sha1

    # Compatibility table: same cursor, cross-region sharing must be refused.
    requests = scenario_a_requests()
    ambiguous = next(t for t in requests if t.token == "Q-U17")
    fake_east = type(ambiguous)("X", "GET /east/page?cursor=17", 40, "east", 17)
    real_west = type(ambiguous)("X", "GET /west/page?cursor=17", 10, "west", 17)
    assert not compatibility(GROUND_TRUTH[("west", 17)], fake_east).compatible
    assert compatibility(GROUND_TRUTH[("west", 17)], real_west).compatible

    # Association reasoning.
    interps = reason(requests, scenario_a_receipts())
    definite, partial, consistent, inconsistent = classify_missing(interps)
    assert ("west", 18) in definite
    assert ("east", 17) in partial
    assert len(consistent) == 1 and len(inconsistent) == 1
    assert consistent[0].assignment["Q-U17"] == ("east", 17)

    # Definitive source kills the wrong interpretation.
    pinned = reason(requests, scenario_a_receipts(), {"Q-U17": ("east", 17)})
    assert all(
        i.consistent == (i.assignment["Q-U17"] == ("east", 17)) for i in pinned
    )

    # Literal cursor reconstruction is demonstrably invalid.
    literal = literal_cursor_reconstruction(requests)
    assert not literal.consistent

    # Shared response needs no new request; server log proves it.
    before = len(server.request_log)
    collector.fetch_cursor("west", 17, allow_shared=True)
    assert len(server.request_log) == before

    # Resend mode records repeat deliveries on the same page.
    server.reset_logs()
    server.enable_resend()
    collector.fetch_cursor("west", 17)
    collector.fetch_cursor("west", 17)
    assert len(server.resend_log) == 1
    server.resend_mode = False

    print("self_check OK: 后继解析、缺页分类、相容表、共享与重发见证全部通过")


if __name__ == "__main__":
    main()
