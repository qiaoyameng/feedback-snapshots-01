#!/usr/bin/env python3
"""理赔封存账/补发账重建的便捷入口，等价于 ``python -m claims_archive.cli``。

示例：
    python scripts/build_claim_ledgers.py demo
    python scripts/build_claim_ledgers.py build --seal-xls claims.xls --receipts receipts.jsonl
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from claims_archive.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
