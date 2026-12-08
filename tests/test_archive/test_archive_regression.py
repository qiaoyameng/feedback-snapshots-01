#  Copyright 2026-Present The CloudEvents Authors
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""Pytest wrappers around the shared archive regression scenarios."""

from __future__ import annotations

from pathlib import Path

import scenarios


def test_same_bytes_survive_every_chunking(tmp_path: Path) -> None:
    scenarios.scenario_same_bytes_many_chunkings(tmp_path / "chunkings")


def test_multibyte_utf8_and_crlf_cuts(tmp_path: Path) -> None:
    scenarios.scenario_multibyte_and_crlf_cuts(tmp_path / "utf8")


def test_closed_json_without_delimiter_is_not_acknowledged(tmp_path: Path) -> None:
    scenarios.scenario_closed_json_without_delimiter(tmp_path / "nodelim")


def test_truncation_retries_only_unacked_tail(tmp_path: Path) -> None:
    scenarios.scenario_truncation_and_retry(tmp_path / "trunc")


def test_kill_between_save_and_confirm_then_reopen(tmp_path: Path) -> None:
    result = scenarios.scenario_kill_between_save_and_confirm(tmp_path / "crash")
    assert result["records"] == 12


def test_earlier_volume_reads_independently(tmp_path: Path) -> None:
    scenarios.scenario_earlier_volume_independent(tmp_path / "volumes")


def test_record_size_cap_is_hard(tmp_path: Path) -> None:
    scenarios.scenario_record_size_cap(tmp_path / "cap")


def test_memory_flat_from_twenty_thousand_to_two_hundred_thousand(
    tmp_path: Path,
) -> None:
    report = scenarios.scenario_memory_scale(tmp_path / "scale")
    assert report["rss_growth_kib"] <= report["limit_kib"]
