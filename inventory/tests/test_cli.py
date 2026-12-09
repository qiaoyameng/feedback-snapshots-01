"""Smoke test for the ``python -m inventory`` acceptance entry point."""

from __future__ import annotations

import pytest

from inventory.__main__ import main

pytestmark = pytest.mark.default


def test_cli_offline_acceptance_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = main([])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "ALL CHECKS PASSED" in captured.out
    assert "PASS" in captured.out
