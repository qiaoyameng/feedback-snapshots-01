"""Machine-local performance and memory gate on a 10,000-line order.

The same three gates as ``performance/reconciliation_benchmark.py``, run with
fewer iterations so the suite stays quick. The standalone script remains the
place for higher-precision numbers.
"""

from __future__ import annotations

import pytest

from performance.reconciliation_benchmark import (
    MEMORY_LIMIT_MIB,
    P95_RATIO_LIMIT,
    run,
)

pytestmark = pytest.mark.benchmark


def test_ten_thousand_line_order_gates() -> None:
    report = run(iterations=15)
    assert report.rules_rejected_over_cap is True
    assert report.legal_publish_replayed_ok is True
    assert report.extra_memory_peak_mib <= MEMORY_LIMIT_MIB
    assert report.p95_ratio <= P95_RATIO_LIMIT
