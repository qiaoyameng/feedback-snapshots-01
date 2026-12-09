"""Pytest acceptance tests for the duty-dashboard solution.

Run from the repository root with any interpreter that has XlsxWriter
(the in-repo package is imported because the root is on ``sys.path`` when
pytest prepends the package parent):

    python3 -m pytest duty_dashboard/test_acceptance.py -v
    .venv/bin/python -m pytest duty_dashboard/test_acceptance.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from duty_dashboard import scenario  # noqa: E402
from duty_dashboard.builder import build_workbook  # noqa: E402
from duty_dashboard.verify import (  # noqa: E402
    XlsxBook,
    check_core_v2,
    check_v1,
    check_robust,
    evidence_blocks,
    run_acceptance,
)


@pytest.fixture(scope="module")
def built_all(tmp_path_factory):
    from duty_dashboard.cli import build_all

    out = tmp_path_factory.mktemp("duty")
    checks, report, _manifest = build_all(out)
    return out, checks, report


def test_full_acceptance_suite_passes(built_all):
    _out, checks, report = built_all
    failures = [c for c in checks if not c.ok]
    assert not failures, "\n".join(f"{c.name}: {c.detail}" for c in failures)


def test_v2_exact_scenario(tmp_path):
    db = tmp_path / "store.sqlite"
    store = scenario.seed_store(db)
    path = tmp_path / "v2.xlsx"
    build_workbook(store, scenario.ISSUANCE_V2, path, scenario.standard_profile())
    store.close()

    book = XlsxBook(path)
    checks = check_core_v2(book)
    failures = [c for c in checks if not c.ok]
    assert not failures, "\n".join(f"{c.name}: {c.detail}" for c in failures)

    blocks = evidence_blocks(book)
    b_wed = blocks["EV|V2|ST-B|2026-12-09|ALL"]
    assert b_wed["ticket_rows"] == {
        "TKT-B-WED-001": "5", "TKT-B-WED-002": "3"}
    assert "EV|V2|ST-A|2026-12-08|ALL" not in blocks


def test_v1_frozen_scope(tmp_path):
    db = tmp_path / "store.sqlite"
    store = scenario.seed_store(db)
    path = tmp_path / "v1.xlsx"
    build_workbook(store, scenario.ISSUANCE_V1, path, scenario.standard_profile())
    store.close()

    book = XlsxBook(path)
    checks = check_v1(book)
    failures = [c for c in checks if not c.ok]
    assert not failures, "\n".join(f"{c.name}: {c.detail}" for c in failures)


def test_robust_same_name_and_batch_swap(tmp_path):
    db = tmp_path / "store.sqlite"
    store = scenario.seed_store(db)
    path = tmp_path / "robust.xlsx"
    build_workbook(store, scenario.ISSUANCE_V3, path, scenario.robust_profile())
    alt_path = tmp_path / "alt.xlsx"
    build_workbook(store, scenario.ISSUANCE_V3, alt_path,
                   scenario.alt_layout_profile())
    store.close()

    for file_path, checker in [(path, check_robust),
                                (alt_path, lambda b: check_robust(b, "alt"))]:
        book = XlsxBook(file_path)
        failures = [c for c in checker(book) if not c.ok]
        assert not failures, f"{file_path.name}: " + "\n".join(
            f"{c.name}: {c.detail}" for c in failures)


def test_run_acceptance_reports_zero_failures(built_all):
    out, _checks, _report = built_all
    checks, report = run_acceptance(out)
    assert all(c.ok for c in checks)
    assert "failed=0" in report


def test_openpyxl_can_open_every_book(built_all):
    openpyxl = pytest.importorskip("openpyxl")
    out, _checks, _report = built_all
    for xlsx in sorted(out.glob("*.xlsx")):
        wb = openpyxl.load_workbook(xlsx)
        assert len(wb.sheetnames) == 8
        chart_count = sum(len(ws._charts) for ws in wb.worksheets)
        assert chart_count == 2, xlsx.name


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
