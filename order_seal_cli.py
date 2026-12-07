#!/usr/bin/env python3
"""Command-line entry point for the sealed order-batch reconciliation demo.

Usage:
    python order_seal_cli.py [--db PATH]

Runs the canonical channel-A/channel-B narrative, the cancel/batch swap and
the old-list replay against Peewee SQLite and prints the acceptance checks.
Exit code is non-zero if any invariant fails.
"""

from __future__ import annotations

from order_seal_scenario import main

if __name__ == "__main__":
    raise SystemExit(main())
