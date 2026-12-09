"""Build small shard fixtures for the scope audit tests."""

from __future__ import annotations

import json
import os

import joblib


def write_shard(path, shard_id, records, source_version="v1", seal=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = {
        "shard_id": shard_id,
        "source_version": source_version,
        "seal": seal or {"seal_id": f"seal-{shard_id}", "algorithm": "test"},
        "records": records,
    }
    joblib.dump(payload, path)
    return path


def measurement(mid, value, **extra):
    record = {"measurement_id": mid, "value": value, "unit": "ms"}
    record.update(extra)
    return record


def case_two_plates(tmp_path):
    """Plate A rejected, plate B confirms sample 2.  Release is 1, then 1/2."""
    input_dir = os.path.join(tmp_path, "input")
    os.makedirs(input_dir)

    plan = {
        "source_version": "v1",
        "groups": [
            {"group_id": "A", "samples": ["1", "2"]},
            {"group_id": "B", "samples": ["1", "2", "3"]},
        ],
    }
    with open(os.path.join(input_dir, "plan.json"), "w", encoding="utf-8") as stream:
        json.dump(plan, stream)

    # Plate B measured samples 1..3; sample 1 and 2 are submitted twice with
    # different shard identities to exercise physical-measurement dedupe.
    write_shard(
        os.path.join(input_dir, "shards", "b-1.joblib"),
        "B1",
        [
            measurement("M-B1", 10, group_id="B", sample_id="1"),
            measurement("M-B2", 11, group_id="B", sample_id="2"),
            measurement("M-B3", 12, group_id="B", sample_id="3"),
        ],
    )
    write_shard(
        os.path.join(input_dir, "shards", "b-2.joblib"),
        "B2",
        [
            measurement("M-B1", 10, group_id="B", sample_id="1"),
            measurement("M-B2", 11, group_id="B", sample_id="2"),
        ],
    )
    # Plate A was measured too; the supervisor rejected it.
    write_shard(
        os.path.join(input_dir, "shards", "a-1.joblib"),
        "A1",
        [
            measurement("M-A1", 20, group_id="A", sample_id="1"),
            measurement("M-A2", 21, group_id="A", sample_id="2"),
        ],
    )

    licenses = os.path.join(input_dir, "licenses")
    os.makedirs(licenses)
    with open(os.path.join(licenses, "v1.json"), "w", encoding="utf-8") as stream:
        json.dump(
            {
                "version": "v1",
                "source_version": "v1",
                "signed": True,
                "issued_at": "2026-12-01T00:00:00+00:00",
                "decisions": [
                    {
                        "ticket_id": "T-A",
                        "group_id": "A",
                        "sample_id": "1",
                        "measurement_id": "M-A1",
                        "status": "rejected",
                    },
                    {
                        "ticket_id": "T-B2",
                        "group_id": "B",
                        "sample_id": "2",
                        "measurement_id": "M-B2",
                        "status": "approved",
                        "qualified": True,
                    },
                ],
            },
            stream,
        )
    with open(os.path.join(licenses, "v2.json"), "w", encoding="utf-8") as stream:
        json.dump(
            {
                "version": "v2",
                "source_version": "v1",
                "parent_version": "v1",
                "signed": True,
                "issued_at": "2026-12-02T00:00:00+00:00",
                "decisions": [
                    {
                        "ticket_id": "T-A",
                        "group_id": "A",
                        "sample_id": "1",
                        "measurement_id": "M-A1",
                        "status": "rejected",
                    },
                    {
                        "ticket_id": "T-B2",
                        "group_id": "B",
                        "sample_id": "2",
                        "measurement_id": "M-B2",
                        "status": "approved",
                        "qualified": True,
                    },
                    {
                        "ticket_id": "T-B3",
                        "group_id": "B",
                        "sample_id": "3",
                        "measurement_id": "M-B3",
                        "status": "approved",
                        "qualified": False,
                    },
                ],
            },
            stream,
        )
    return input_dir


def case_withdrawal(tmp_path):
    input_dir = os.path.join(tmp_path, "input")
    os.makedirs(input_dir)
    with open(os.path.join(input_dir, "plan.json"), "w", encoding="utf-8") as stream:
        json.dump(
            {
                "source_version": "v1",
                "groups": [{"group_id": "A", "samples": ["1", "2"]}],
            },
            stream,
        )
    write_shard(
        os.path.join(input_dir, "shards", "a.joblib"),
        "A1",
        [
            measurement("M-1", 5, group_id="A", sample_id="1"),
            measurement("M-2", 6, group_id="A", sample_id="2"),
        ],
    )
    licenses = os.path.join(input_dir, "licenses")
    os.makedirs(licenses)
    with open(os.path.join(licenses, "v1.json"), "w", encoding="utf-8") as stream:
        json.dump(
            {
                "version": "v1",
                "signed": True,
                "decisions": [
                    {
                        "ticket_id": "T1",
                        "group_id": "A",
                        "sample_id": "1",
                        "status": "approved",
                        "qualified": True,
                        "issued_at": "2026-12-01T00:00:00+00:00",
                    }
                ],
            },
            stream,
        )
    with open(os.path.join(licenses, "v2.json"), "w", encoding="utf-8") as stream:
        json.dump(
            {
                "version": "v2",
                "parent_version": "v1",
                "signed": True,
                "decisions": [
                    {
                        "ticket_id": "T1",
                        "group_id": "A",
                        "sample_id": "1",
                        "status": "approved",
                        "qualified": True,
                        "issued_at": "2026-12-01T00:00:00+00:00",
                    },
                    {
                        "ticket_id": "T2",
                        "group_id": "A",
                        "sample_id": "1",
                        "status": "approved",
                        "issued_at": "2026-12-02T00:00:00+00:00",
                        "qualified": True,
                        "admitted_value": 5,
                    },
                ],
            },
            stream,
        )
    with open(os.path.join(licenses, "v3.json"), "w", encoding="utf-8") as stream:
        json.dump(
            {
                "version": "v3",
                "parent_version": "v2",
                "signed": True,
                "decisions": [
                    {
                        "ticket_id": "T1",
                        "group_id": "A",
                        "sample_id": "1",
                        "status": "approved",
                        "qualified": True,
                        "issued_at": "2026-12-01T00:00:00+00:00",
                    },
                    {
                        "ticket_id": "T2",
                        "group_id": "A",
                        "sample_id": "1",
                        "status": "withdrawn",
                        "issued_at": "2026-12-03T00:00:00+00:00",
                        "withdraws": "T2",
                    },
                ],
            },
            stream,
        )
    return input_dir
