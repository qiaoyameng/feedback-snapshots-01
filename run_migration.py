#!/usr/bin/env python3
"""Convenience entry point for the GSB-1109-63021 migration toolkit.

Usage:
    .venv/bin/python run_migration.py demo
    .venv/bin/python run_migration.py verify --root artifacts/GSB1109-PERSONAL-63021
    .venv/bin/python run_migration.py query jia-doublewrite
"""

from gsb_dicom_migration.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
