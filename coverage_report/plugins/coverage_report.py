"""Thin Datasette plugin entry point.

The report builder lives one directory up; Datasette loads every module in
--plugins-dir, so only this shim is exposed as a plugin.
"""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent.parent))

from coverage_report.datasette_plugin import startup  # noqa: F401,E402
