#!/usr/bin/env python3
"""Convenience entry point: ``python run_tests.py`` from the package root."""

from __future__ import annotations

import os
import sys
import unittest

if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    loader = unittest.TestLoader()
    suite = loader.discover(start_dir="tests", pattern="test_*.py",
                            top_level_dir=os.path.dirname(os.path.abspath(__file__)))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
