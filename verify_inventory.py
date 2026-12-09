#!/usr/bin/env python3
"""Convenience entry point for the inventory consistency contract checks.

Runs the offline acceptance scenario (deterministic in-memory read port, no
MongoDB required) and exits non-zero if any contract check fails.  All
arguments are forwarded to ``python -m inventory``; for a real MongoDB run::

    python verify_inventory.py --mongo-uri mongodb://localhost:27017 \
        --db commerce --collection products --shop shop-bench --seed 20000

The full implementation and API documentation live in ``inventory/README.md``.
"""

from __future__ import annotations

import sys

from inventory.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
