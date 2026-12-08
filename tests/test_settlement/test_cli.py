#  Copyright 2018-Present The CloudEvents Authors
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain a
#    copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

import json
from pathlib import Path

import pytest

from cloudevents.core.formats.json import JSONFormat
from cloudevents.core.v1.event import CloudEvent
from cloudevents.settlement.cli import main
from cloudevents.settlement.events import make_event

DAY = "2026-12-08"


def _write_events(path: Path, events: list[CloudEvent]) -> None:
    fmt = JSONFormat()
    with open(path, "w", encoding="utf-8") as handle:
        for event in events:
            handle.write(fmt.write(event).decode("utf-8") + "\n")


def test_cli_ingest_settle_reopen_patch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = str(tmp_path / "inbox.db")
    archive = str(tmp_path / "archive")
    events_file = tmp_path / "events.jsonl"
    _write_events(
        events_file,
        [
            make_event(f"source-{i}", seq, DAY, qty=seq)
            for i in range(2)
            for seq in range(1, 6)
        ],
    )

    assert main(["ingest", "--db", db, "--events", str(events_file)]) == 0
    assert json.loads(capsys.readouterr().out)["ingested"] == 10

    settle_args = [
        "settle",
        "--db",
        db,
        "--archive",
        archive,
        "--day",
        DAY,
        "--expected",
        "source-0=5,source-1=5",
    ]
    assert main(settle_args) == 0
    manifest = json.loads(capsys.readouterr().out)
    assert manifest["valid_count"] == 10
    assert manifest["version"] == 1

    assert main(["receipts", "--db", db, "--day", DAY]) == 0
    receipts = json.loads(capsys.readouterr().out)
    assert receipts["source-0"]["high_watermark"] == 5

    _write_events(
        tmp_path / "late.jsonl",
        [make_event("source-1", 6, DAY, qty=6, event_id="source-1-6-late")],
    )
    assert main(["ingest", "--db", db, "--events", str(tmp_path / "late.jsonl")]) == 0
    capsys.readouterr()

    assert (
        main(
            [
                "patch",
                "--db",
                db,
                "--archive",
                archive,
                "--day",
                DAY,
                "--source",
                "source-1",
                "--seq-from",
                "6",
                "--seq-to",
                "6",
            ]
        )
        == 0
    )
    patched = json.loads(capsys.readouterr().out)
    assert patched["version"] == 2
    assert patched["based_on_version"] == 1

    assert (
        main(
            [
                "reopen",
                "--db",
                db,
                "--archive",
                archive,
                "--day",
                DAY,
            ]
        )
        == 0
    )
    reopened = json.loads(capsys.readouterr().out)
    assert reopened["verified"] is True


def test_cli_settle_reports_blocking_gap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = str(tmp_path / "inbox.db")
    archive = str(tmp_path / "archive")
    events_file = tmp_path / "events.jsonl"
    _write_events(
        events_file,
        [make_event("source-0", seq, DAY) for seq in range(1, 4)],
    )
    main(["ingest", "--db", db, "--events", str(events_file)])
    capsys.readouterr()

    code = main(
        [
            "settle",
            "--db",
            db,
            "--archive",
            archive,
            "--day",
            DAY,
            "--expected",
            "source-0=5",
        ]
    )
    assert code == 2
    assert "blocked" in json.loads(capsys.readouterr().out)
