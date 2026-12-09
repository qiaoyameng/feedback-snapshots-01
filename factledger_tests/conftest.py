"""Pytest configuration for the fact_table acceptance suite.

Ensures the repository root is importable regardless of how pytest is
launched, and marks every unmarked test with the repository's ``default``
marker so the root ``pyproject.toml`` addopts filter
(``-m "default or default_async"``) does not deselect this suite.
"""

from __future__ import annotations

import pathlib
import sys

import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if not any(marker.name in {"default", "default_async"} for marker in item.iter_markers()):
            if any(marker.name == "asyncio" for marker in item.iter_markers()):
                item.add_marker(pytest.mark.default_async)
            else:
                item.add_marker(pytest.mark.default)
