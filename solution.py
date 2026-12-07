#!/usr/bin/env python3
"""Entry point for the locked-history net-value caliber migration.

The full state-machine design and the narrated scenario live in
``net_caliber_migration.py``.  Run from the repository root with::

    .venv/bin/python solution.py [--db net_caliber.db]
"""

from net_caliber_migration import main

if __name__ == "__main__":
    raise SystemExit(main())
