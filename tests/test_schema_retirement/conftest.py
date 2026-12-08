"""Fixtures for schema-retirement tests.

A small deterministic archive is generated on demand; tests that only need a
couple of volumes build them by hand so they stay readable.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from schema_retirement import scenario


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session")
def drill_archive(tmp_path_factory, repo_root) -> Path:
    root = tmp_path_factory.mktemp("drill") / "archive"
    scenario.generate(root)
    return root


@pytest.fixture()
def fresh_archive(tmp_path) -> Path:
    root = tmp_path / "archive"
    scenario.generate(root)
    return root


def run_cli(repo_root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "schema_retirement", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )


def read_report(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))
