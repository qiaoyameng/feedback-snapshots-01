#!/usr/bin/env python3
"""Root acceptance entrypoint for GSB1109-PERSONAL-62933.

Usage:
    .venv/bin/python verify.py [--perf-n 100000] [--output acceptance-report.json]

Runs the full HTTP+AMQP CloudEvents dual-channel acceptance with real
binding round trips, external signed issuance receipts, cutover/recovery
backfill, the 100k p95 isolation gate and independent journal reopen.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from siteintake.acceptance import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
