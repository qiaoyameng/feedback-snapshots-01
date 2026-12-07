"""
Regression tests for binary column round-trips and versioned handoffs.

The fixtures exercise the real JSON import path, both CSV readers (the CLI
``--csv`` importer and ``rows_from_file()``) and the actual SQLite storage
classes via ``typeof()`` and raw values.
"""

import io
import json

import pytest

from sqlite_utils import Database
from sqlite_utils.cli import cli
from sqlite_utils.handoff import (
    HandoffConflict,
    HandoffInvalid,
    HandoffVersionMismatch,
    apply_handoff,
    read_handoff_duplicates,
    read_handoff_version,
)
from sqlite_utils.utils import Format, rows_from_file

from click.testing import CliRunner


BASE64_TEXT = "AA=="
BLOB_ZERO = b"\x00"
OTHER_BASE64_TEXT = "AQ=="
OTHER_BLOB = b"\x01"


def _typeof_values(db, table="payloads"):
    return {
        row["id"]: (row["type"], row["value"])
        for row in db.query(
            "select id, typeof(payload) as type, payload as value "
            "from {} order by id".format(table)
        )
    }


def _seed_target(db, table="payloads"):
    # Records 5 and 6 deliberately already hold old values, so an explicit
    # NULL or a missing field must be distinguished from "nothing changed".
    db.table(table).insert_all(
        [
            {"id": 5, "payload": "OLD5"},
            {"id": 6, "payload": "OLD6"},
        ],
        pk="id",
    )


# The six JSON start points from the scenario: ordinary text that looks like
# base64, actual bytes 00, an empty BLOB, empty text, SQL NULL and a missing
# field - with the last two overwriting old values on the target.
JSON_DOCUMENTS = [
    {"id": 1, "payload": "AA=="},
    {"id": 2, "payload": {"$base64": True, "encoded": "AA=="}},
    {"id": 3, "payload": {"$base64": True, "encoded": ""}},
    {"id": 4, "payload": ""},
    {"id": 5, "payload": None},
    {"id": 6},
]


def test_json_import_round_trip_six_start_points(tmpdir):
    json_path = str(tmpdir / "payloads.json")
    db_path = str(tmpdir / "payloads.db")
    with open(json_path, "w", encoding="utf-8") as fp:
        json.dump(JSON_DOCUMENTS, fp)

    db = Database(db_path)
    _seed_target(db)
    result = CliRunner().invoke(
        cli, ["upsert", db_path, "payloads", json_path, "--pk", "id"]
    )
    assert result.exit_code == 0, result.output
    db = Database(db_path)

    actual = _typeof_values(db)
    assert actual[1] == ("text", BASE64_TEXT)
    assert actual[2] == ("blob", BLOB_ZERO)
    assert actual[3] == ("blob", b"")
    assert actual[4] == ("text", "")
    # explicit NULL must clear the old value
    assert actual[5] == ("null", None)
    # a missing field leaves the old value alone
    assert actual[6] == ("text", "OLD6")

    # JSON output uses the base64 envelope for BLOBs, and plain values
    # otherwise - including empty BLOB vs empty text.
    result = CliRunner().invoke(cli, [db_path, "select id, payload from payloads"])
    assert result.exit_code == 0, result.output
    decoded = json.loads(result.output)
    assert decoded == [
        {"id": 1, "payload": "AA=="},
        {"id": 2, "payload": {"$base64": True, "encoded": "AA=="}},
        {"id": 3, "payload": {"$base64": True, "encoded": ""}},
        {"id": 4, "payload": ""},
        {"id": 5, "payload": None},
        {"id": 6, "payload": "OLD6"},
    ]
    assert result.output.count('"$base64": true') == 2


def test_rows_from_file_keeps_duplicate_csv_columns():
    data = "id,payload,payload\n7,AA==,00\n8,BB==,AQ==\n"
    rows, detected = rows_from_file(
        io.BytesIO(data.encode("utf-8")), format=Format.CSV
    )
    assert detected == Format.CSV
    assert list(rows) == [
        {"id": "7", "payload": "AA==", "payload_2": "00"},
        {"id": "8", "payload": "BB==", "payload_2": "AQ=="},
    ]
    # Format auto-detection must not collapse the duplicate either
    rows, detected = rows_from_file(io.BytesIO(data.encode("utf-8")))
    assert detected == Format.CSV
    assert list(rows) == [
        {"id": "7", "payload": "AA==", "payload_2": "00"},
        {"id": "8", "payload": "BB==", "payload_2": "AQ=="},
    ]


@pytest.mark.parametrize("duplicate_suffix", ("", "_2"))
def test_cli_csv_import_keeps_duplicate_csv_columns(tmpdir, duplicate_suffix):
    db_path = str(tmpdir / "dupes.db")
    data = "id,payload,payload\n7,AA==,00\n"
    result = CliRunner().invoke(
        cli, ["insert", db_path, "t", "-", "--csv", "--pk", "id"], input=data
    )
    assert result.exit_code == 0, result.output
    db = Database(db_path)
    # Both visible cells survive as separate columns; the second one is
    # name_2 by the same convention used for duplicated query columns.
    assert list(db.table("t").rows) == [
        {"id": 7, "payload": "AA==", "payload_2": 0}
    ]
    # The second cell "00" looks like an integer and was typed as such, while
    # the first stays text - no base64 guessing happened in either place.
    assert db.execute(
        "select typeof(payload), typeof(payload_2), payload, payload_2 from t"
    ).fetchone() == ("text", "integer", "AA==", 0)


# --- Handoff tests ---------------------------------------------------------

SOURCE = "archive.csv"

V1_MANIFEST = {
    "version": "v1",
    "source_file": SOURCE,
    "records": {
        # Ordinary text that happens to look like base64
        "1": {"payload": {"kind": "text"}},
        # Real bytes 00
        "2": {"payload": {"kind": "blob"}},
        # Empty BLOB
        "3": {"payload": {"kind": "blob"}},
        # Empty text
        "4": {"payload": {"kind": "text"}},
        # Explicit NULL clears the old value
        "5": {"payload": {"kind": "null"}},
        # Missing field leaves the old value untouched
        "6": {"payload": {"kind": "missing"}},
    },
}

# v1 CSV - the visible cells for the six records. The duplicate "payload"
# column is a harmless reflow artefact that must not be written.
V1_CSV = (
    "_handoff_version,id,payload,payload\n"
    "v1,1,AA==,00\n"
    "v1,2,AA==,00\n"
    "v1,3,,00\n"
    "v1,4,,00\n"
    "v1,5,,00\n"
    "v1,6,,00\n"
)

# v2 drops the duplicate column and reflows the header order. The former
# empty BLOB row (3) now carries ordinary empty text that must be preserved.
V2_CSV = (
    "_handoff_version,id,note,payload\n"
    "v2,1,x,AA==\n"
    "v2,2,x,AA==\n"
    "v2,3,x,\n"
    "v2,4,x,\n"
    "v2,5,x,\n"
    "v2,6,x,\n"
)

V2_MANIFEST = {
    "version": "v2",
    "source_file": SOURCE,
    "records": {
        "1": {"payload": {"kind": "text"}},
        "2": {"payload": {"kind": "blob"}},
        "3": {"payload": {"kind": "text"}},
        "4": {"payload": {"kind": "text"}},
        "5": {"payload": {"kind": "null"}},
        "6": {"payload": {"kind": "missing"}},
    },
}


def _seed_handoff_target(db, table="payloads"):
    _seed_target(db, table)


def test_handoff_manifest_arriving_first_writes_nothing(tmpdir):
    db = Database(str(tmpdir / "handoff.db"))
    _seed_handoff_target(db)
    outcome = apply_handoff(
        db, "payloads", source_file=SOURCE, manifest=json.dumps(V1_MANIFEST)
    )
    assert outcome.status == "awaiting-data"
    # The target table is untouched
    assert _typeof_values(db) == {
        5: ("text", "OLD5"),
        6: ("text", "OLD6"),
    }
    assert read_handoff_duplicates(db, SOURCE, "v1") == []

    # The data arrives and completes v1 atomically
    outcome = apply_handoff(db, "payloads", source_file=SOURCE, data=V1_CSV)
    assert outcome.status == "applied"
    assert outcome.records_written == 6
    assert actual_v1(db) == {
        1: ("text", BASE64_TEXT),
        2: ("blob", BLOB_ZERO),
        3: ("blob", b""),
        4: ("text", ""),
        5: ("null", None),
        6: ("text", "OLD6"),
    }
    # Duplicate CSV cells were audited, not written. Record 6's manifest
    # declares the field missing, so neither occurrence was bound.
    duplicates = read_handoff_duplicates(db, SOURCE, "v1")
    assert {(d["record"], d["occurrence"], d["csv_value"]) for d in duplicates} == (
        {(record, 2, "00") for record in ("1", "2", "3", "4", "5")}
        | {("6", 1, ""), ("6", 2, "00")}
    )


def actual_v1(db, table="payloads"):
    return _typeof_values(db, table)


def test_handoff_v2_data_then_late_manifest_keeps_v1_readable(tmpdir):
    db = Database(str(tmpdir / "handoff.db"))
    _seed_handoff_target(db)

    # v1 data and manifest arrive in the "wrong" order but both are valid
    assert apply_handoff(
        db, "payloads", source_file=SOURCE, data=V1_CSV
    ).status == "awaiting-manifest"
    assert apply_handoff(
        db, "payloads", source_file=SOURCE, manifest=json.dumps(V1_MANIFEST)
    ).status == "applied"
    v1_values = actual_v1(db)

    # v2 CSV arrives reflowed, with the former empty BLOB now ordinary empty
    # text. Its manifest has not arrived yet.
    outcome = apply_handoff(db, "payloads", source_file=SOURCE, data=V2_CSV)
    assert outcome.status == "awaiting-manifest"
    # Nothing from v2 may be written - not even the rows the old v1 manifest
    # would have made sense of.
    assert actual_v1(db) == v1_values

    # While v2 is pending it must still be possible to read v1
    v1 = read_handoff_version(db, SOURCE, "v1")
    assert v1["records"]["3"]["payload"] == {"kind": "blob", "value": b"", "occurrence": 1}
    assert v1["records"]["5"]["payload"] == {"kind": "null", "value": None, "occurrence": 1}
    assert v1["records"]["6"]["payload"] == {"kind": "missing", "value": None, "occurrence": 1}

    # The v2 manifest arrives; now v2 applies and each cell is checked
    outcome = apply_handoff(
        db, "payloads", source_file=SOURCE, manifest=json.dumps(V2_MANIFEST)
    )
    assert outcome.status == "applied"
    assert actual_v1(db) == {
        1: ("text", BASE64_TEXT),
        2: ("blob", BLOB_ZERO),
        3: ("text", ""),  # empty BLOB became ordinary empty text
        4: ("text", ""),
        5: ("null", None),
        6: ("text", "OLD6"),
    }
    # v1 is still readable after v2 changed the same column
    assert read_handoff_version(db, SOURCE, "v1")["records"]["3"]["payload"] == {
        "kind": "blob",
        "value": b"",
        "occurrence": 1,
    }
    v2 = read_handoff_version(db, SOURCE, "v2")
    assert v2["records"]["3"]["payload"] == {
        "kind": "text",
        "value": "",
        "occurrence": 1,
    }


def test_handoff_reflow_and_repeated_column_keeps_original_row_auditable(tmpdir):
    db = Database(str(tmpdir / "handoff.db"))
    _seed_handoff_target(db)
    apply_handoff(db, "payloads", source_file=SOURCE, data=V1_CSV, manifest=json.dumps(V1_MANIFEST))
    before = actual_v1(db)

    # Second source with the same record numbers, ordinary text receipt, but
    # one column is duplicated during reflow. The duplicate must not overwrite
    # what the manifest already established.
    second = (
        "_handoff_version,id,payload,payload\n"
        "v3,1,AA==,AA==\n"
        "v3,2,ZZ==,ZZ==\n"
        "v3,3,keep,keep\n"
        "v3,4,keep,keep\n"
        "v3,5,keep,keep\n"
        "v3,6,keep,keep\n"
    )
    second_manifest = {
        "version": "v3",
        "source_file": "receipt.csv",
        "records": {
            "1": {"payload": {"kind": "text"}},
            "2": {"payload": {"kind": "text"}},
            "3": {"payload": {"kind": "text"}},
            "4": {"payload": {"kind": "text"}},
            "5": {"payload": {"kind": "null"}},
            "6": {"payload": {"kind": "missing"}},
        },
    }
    outcome = apply_handoff(
        db,
        "payloads",
        source_file="receipt.csv",
        data=second,
        manifest=json.dumps(second_manifest),
    )
    assert outcome.status == "applied"
    # Records 1-2 from the second source really are text now; record 3 is
    # ordinary text, not the old empty BLOB; record 5 is an explicit NULL;
    # record 6 is still untouched.
    assert actual_v1(db) == {
        1: ("text", BASE64_TEXT),
        2: ("text", "ZZ=="),
        3: ("text", "keep"),
        4: ("text", "keep"),
        5: ("null", None),
        6: ("text", "OLD6"),
    }
    duplicates = read_handoff_duplicates(db, "receipt.csv", "v3")
    record_1 = [d for d in duplicates if d["record"] == "1"]
    assert record_1 == [
        {
            "table": "payloads",
            "record": "1",
            "column_name": "payload",
            "occurrence": 2,
            "csv_key": "payload_2",
            "csv_value": "AA==",
            "applied_key": "payload",
            "applied_kind": "text",
        }
    ]
    # Original v1 rows remain auditable after the second source's writes
    v1 = read_handoff_version(db, SOURCE, "v1")
    assert v1["records"]["2"]["payload"]["kind"] == "blob"
    assert before[2] == ("blob", BLOB_ZERO)


def test_handoff_version_mismatch_is_rejected_without_writes(tmpdir):
    db = Database(str(tmpdir / "handoff.db"))
    _seed_handoff_target(db)
    with pytest.raises(HandoffVersionMismatch):
        apply_handoff(
            db,
            "payloads",
            source_file=SOURCE,
            data=V2_CSV,
            manifest=json.dumps(V1_MANIFEST),
        )
    assert _typeof_values(db) == {5: ("text", "OLD5"), 6: ("text", "OLD6")}


def test_handoff_conflicting_resend_is_rejected(tmpdir):
    db = Database(str(tmpdir / "handoff.db"))
    _seed_handoff_target(db)
    apply_handoff(
        db, "payloads", source_file=SOURCE, data=V1_CSV, manifest=json.dumps(V1_MANIFEST)
    )
    with pytest.raises(HandoffConflict):
        apply_handoff(
            db,
            "payloads",
            source_file=SOURCE,
            data="_handoff_version,id,payload\nv1,1,AA==\nv1,2,AA==\nv1,3,\nv1,4,\nv1,5,\nv1,6,\n",
            manifest=json.dumps(V1_MANIFEST),
        )
    # The applied release is unchanged
    assert actual_v1(db)[3] == ("blob", b"")


def test_handoff_invalid_blob_base64_rolls_back(tmpdir):
    db = Database(str(tmpdir / "handoff.db"))
    _seed_handoff_target(db)
    manifest = {
        "version": "bad",
        "source_file": SOURCE,
        "records": {
            "1": {"payload": {"kind": "blob"}},
            "2": {"payload": {"kind": "blob"}},
            "3": {"payload": {"kind": "blob"}},
            "4": {"payload": {"kind": "text"}},
            "5": {"payload": {"kind": "null"}},
            "6": {"payload": {"kind": "missing"}},
        },
    }
    csv_data = (
        "_handoff_version,id,payload\n"
        "bad,1,not base64!\n"
        "bad,2,AA==\n"
        "bad,3,\n"
        "bad,4,\n"
        "bad,5,\n"
        "bad,6,\n"
    )
    with pytest.raises(HandoffInvalid):
        apply_handoff(
            db, "payloads", source_file=SOURCE, data=csv_data, manifest=json.dumps(manifest)
        )
    assert _typeof_values(db) == {5: ("text", "OLD5"), 6: ("text", "OLD6")}


def test_handoff_missing_field_keeps_unmentioned_old_column(tmpdir):
    db = Database(str(tmpdir / "handoff.db"))
    _seed_handoff_target(db)
    apply_handoff(
        db, "payloads", source_file=SOURCE, data=V1_CSV, manifest=json.dumps(V1_MANIFEST)
    )
    v1_values = _typeof_values(db)

    # v3 omits the payload column entirely for record 6, while declaring the
    # other rows it does provide. The old payload value must survive.
    data = (
        "_handoff_version,id\n"
        "v3,1\n"
        "v3,2\n"
        "v3,3\n"
        "v3,4\n"
        "v3,5\n"
        "v3,6\n"
    )
    manifest = {
        "version": "v3",
        "source_file": "note.csv",
        "records": {
            "1": {"note": {"kind": "text"}},
            "2": {"note": {"kind": "text"}},
            "3": {"note": {"kind": "text"}},
            "4": {"note": {"kind": "text"}},
            "5": {"note": {"kind": "text"}},
            "6": {"note": {"kind": "text"}},
        },
    }
    # The CSV has no note column: this manifest cannot be satisfied.
    with pytest.raises(HandoffInvalid):
        apply_handoff(
            db, "payloads", source_file="note.csv", data=data, manifest=json.dumps(manifest)
        )
    assert _typeof_values(db) == v1_values


def test_handoff_reapplying_identical_release_is_a_noop(tmpdir):
    db = Database(str(tmpdir / "handoff.db"))
    _seed_handoff_target(db)
    first = apply_handoff(
        db, "payloads", source_file=SOURCE, data=V1_CSV, manifest=json.dumps(V1_MANIFEST)
    )
    assert first.status == "applied"
    second = apply_handoff(
        db, "payloads", source_file=SOURCE, data=V1_CSV, manifest=json.dumps(V1_MANIFEST)
    )
    assert second.status == "already-applied"
    assert second.data_sha256 == first.data_sha256
    assert second.manifest_sha256 == first.manifest_sha256


def test_handoff_rows_from_file_data_source_matches_cli_source(tmpdir):
    # The handoff accepts the same bytes that rows_from_file reads; both
    # readers keep the duplicated cell addressable.
    db = Database(str(tmpdir / "handoff.db"))
    _seed_handoff_target(db)
    rows, detected = rows_from_file(io.BytesIO(V1_CSV.encode("utf-8")), format=Format.CSV)
    assert detected == Format.CSV
    first = next(iter(rows))
    assert first["payload"] == "AA=="
    assert first["payload_2"] == "00"
    outcome = apply_handoff(
        db, "payloads", source_file=SOURCE, data=V1_CSV, manifest=json.dumps(V1_MANIFEST)
    )
    assert outcome.status == "applied"


def test_handoff_cli_manifest_then_data(tmpdir):
    db_path = str(tmpdir / "handoff.db")
    csv_path = str(tmpdir / "v1.csv")
    manifest_path = str(tmpdir / "v1.json")
    with open(csv_path, "w", encoding="utf-8") as fp:
        fp.write(V1_CSV)
    with open(manifest_path, "w", encoding="utf-8") as fp:
        json.dump(V1_MANIFEST, fp)
    db = Database(db_path)
    _seed_handoff_target(db)

    result = CliRunner().invoke(
        cli, ["handoff", db_path, "payloads", "--source", SOURCE, "--manifest", manifest_path]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["status"] == "awaiting-data"
    assert _typeof_values(db) == {5: ("text", "OLD5"), 6: ("text", "OLD6")}

    result = CliRunner().invoke(
        cli, ["handoff", db_path, "payloads", "--source", SOURCE, "--data", csv_path]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "applied"
    assert payload["records_written"] == 6
    assert actual_v1(db) == {
        1: ("text", BASE64_TEXT),
        2: ("blob", BLOB_ZERO),
        3: ("blob", b""),
        4: ("text", ""),
        5: ("null", None),
        6: ("text", "OLD6"),
    }

    # Re-sending both artifacts is recorded as already-applied, not rewritten
    result = CliRunner().invoke(
        cli,
        [
            "handoff",
            db_path,
            "payloads",
            "--source",
            SOURCE,
            "--data",
            csv_path,
            "--manifest",
            manifest_path,
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["status"] == "already-applied"


def test_handoff_cli_error_is_a_clean_click_error(tmpdir):
    db_path = str(tmpdir / "handoff.db")
    result = CliRunner().invoke(
        cli, ["handoff", db_path, "payloads", "--source", SOURCE]
    )
    assert result.exit_code == 1
    assert result.output.startswith("Error: Provide --data, --manifest or both")
    assert result.exception is None or isinstance(result.exception, SystemExit)
