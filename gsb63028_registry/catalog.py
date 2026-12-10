"""UTF-8 current-search catalog.

The catalog is the "new directory" view: every audited alias is normalised
to Unicode NFC and stored as UTF-8 JSON/CSV/SQLite, while each row keeps a
hard pointer to the original DICOM sample, the exact raw field bytes and
the declaring Specific Character Set.  Search never rewrites the evidence.
"""

from __future__ import annotations

import csv
import json
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any, Iterable

from . import spec


def nfc(text: str) -> str:
    """Normalise a decoded alias to NFC for unified UTF-8 retrieval."""
    return unicodedata.normalize("NFC", text)


def normalize_query(query: str) -> str:
    return nfc(query.strip())


def search_rows(
    rows: Iterable[dict[str, Any]],
    query: str,
    *,
    include_history: bool = False,
    mode: str = "substring",
) -> list[dict[str, Any]]:
    """Return catalog rows matching ``query``.

    Matching runs against the NFC alias (Chinese), the English alias and the
    component code.  ``mode="exact"`` requires equality with the Chinese
    alias; ``mode="substring"`` (default) does a case-folded substring match
    across the searchable text fields.
    """
    needle = normalize_query(query)
    if not needle:
        return []

    hits: list[dict[str, Any]] = []
    for row in rows:
        if not include_history and row.get("catalog_status") != "current":
            continue
        alias_utf8 = row.get("alias_utf8", "")
        alias_en = row.get("alias_en", "")
        component_code = row.get("component_code", "")
        if mode == "exact":
            matched = nfc(alias_utf8) == needle
        else:
            haystack = "\n".join(
                [
                    nfc(alias_utf8),
                    alias_en.casefold(),
                    component_code.casefold(),
                    row.get("registration_id", "").casefold(),
                ]
            )
            matched = needle.casefold() in haystack
        if matched:
            hits.append(row)

    order = {occ_id: i for i, occ_id in enumerate(o.occ_id for o in spec.OCCURRENCES)}
    hits.sort(key=lambda r: order.get(r["occ_id"], 10_000))
    return hits


def hit_brief(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "occ_id": row["occ_id"],
        "registration_id": row["registration_id"],
        "component_code": row["component_code"],
        "component_name_zh": row["component_name_zh"],
        "alias_utf8": row["alias_utf8"],
        "alias_en": row["alias_en"],
        "display_alias_decoded": row.get("decoded_alias", row.get("display_alias_decoded", "")),
        "workstation_id": row["workstation_id"],
        "site_name_zh": row["site_name_zh"],
        "artifact_path": row["artifact_path"],
        "dicom_locator_human": row["dicom_locator_human"],
        "scs_declared": row["scs_declared"],
        "effective_python_encodings": row["effective_python_encodings"],
        "raw_field_hex": row["raw_field_hex"],
        "generation": row["generation"],
        "catalog_status": row["catalog_status"],
        "parent_dependent": row["parent_dependent"],
    }


def run_query_demos(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    demos: list[dict[str, Any]] = []
    for demo in spec.QUERY_DEMOS:
        hits = search_rows(
            rows,
            demo["query"],
            include_history=demo["include_history"],
            mode="exact",
        )
        demos.append(
            {
                "query": demo["query"],
                "normalized_query": normalize_query(demo["query"]),
                "include_history": demo["include_history"],
                "purpose_zh": demo["purpose_zh"],
                "expected_occ_ids": list(demo["expect_occ_ids"]),
                "actual_occ_ids": [h["occ_id"] for h in hits],
                "passed": [h["occ_id"] for h in hits] == list(demo["expect_occ_ids"]),
                "hits": [hit_brief(h) for h in hits],
            }
        )
    return demos


def write_json_catalog(
    rows: list[dict[str, Any]],
    demos: list[dict[str, Any]],
    path: Path,
) -> None:
    payload = {
        "schema": "gsb63028-utf8-alias-catalog/1",
        "scenario_id": spec.SCENARIO_ID,
        "title_zh": spec.SCENARIO_TITLE_ZH,
        "data_scope": "fictional-device-names-only",
        "fictional_notice_zh": spec.FICTIONAL_NOTICE_ZH,
        "normalization": "DICOM decode per (0008,0005), then Unicode NFC; stored as UTF-8",
        "record_count": len(rows),
        "current_record_count": sum(1 for r in rows if r["catalog_status"] == "current"),
        "query_demos": demos,
        "records": [hit_brief(r) | {"catalog_row": True} for r in rows],
    }
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )


def write_csv_catalog(rows: list[dict[str, Any]], path: Path) -> None:
    columns = [
        "occ_id",
        "registration_id",
        "component_code",
        "component_name_zh",
        "alias_utf8",
        "alias_en",
        "workstation_id",
        "site_name_zh",
        "generation",
        "catalog_status",
        "scs_declared",
        "effective_python_encodings",
        "raw_field_hex",
        "stored_length",
        "artifact_path",
        "dicom_locator_human",
        "parent_dependent",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            flat = dict(row)
            flat["scs_declared"] = json.dumps(row["scs_declared"], ensure_ascii=False)
            flat["effective_python_encodings"] = ",".join(
                row["effective_python_encodings"]
            )
            writer.writerow(flat)


def write_sqlite_catalog(rows: list[dict[str, Any]], path: Path) -> None:
    if path.exists():
        path.unlink()
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            """
            CREATE TABLE aliases (
                occ_id TEXT PRIMARY KEY,
                registration_id TEXT NOT NULL,
                component_code TEXT NOT NULL,
                component_name_zh TEXT NOT NULL,
                alias_utf8 TEXT NOT NULL,
                alias_en TEXT NOT NULL,
                workstation_id TEXT NOT NULL,
                site_name_zh TEXT NOT NULL,
                generation TEXT NOT NULL,
                catalog_status TEXT NOT NULL,
                scs_declared TEXT NOT NULL,
                effective_encodings TEXT NOT NULL,
                raw_field_hex TEXT NOT NULL,
                stored_length INTEGER NOT NULL,
                artifact_path TEXT NOT NULL,
                dicom_locator_human TEXT NOT NULL,
                parent_dependent INTEGER NOT NULL
            )
            """
        )
        for row in rows:
            connection.execute(
                """
                INSERT INTO aliases VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["occ_id"],
                    row["registration_id"],
                    row["component_code"],
                    row["component_name_zh"],
                    row["alias_utf8"],
                    row["alias_en"],
                    row["workstation_id"],
                    row["site_name_zh"],
                    row["generation"],
                    row["catalog_status"],
                    json.dumps(row["scs_declared"], ensure_ascii=False),
                    ",".join(row["effective_python_encodings"]),
                    row["raw_field_hex"],
                    row["stored_length"],
                    row["artifact_path"],
                    row["dicom_locator_human"],
                    1 if row["parent_dependent"] else 0,
                ),
            )
        connection.execute(
            "CREATE INDEX idx_alias_utf8 ON aliases(alias_utf8)"
        )
        connection.execute(
            "CREATE INDEX idx_registration ON aliases(registration_id)"
        )
        # FTS5 is available in the standard python.org / uv CPython builds.
        # The trigram tokenizer gives useful CJK substring retrieval (CJK
        # text has no spaces for unicode61 word boundaries); fall back to the
        # default unicode61 tokenizer where trigram is unavailable.
        fts_columns = (
            "occ_id UNINDEXED, alias_utf8, alias_en, component_code, "
            "workstation_id, content='aliases', content_rowid='rowid'"
        )
        try:
            connection.execute(
                f"CREATE VIRTUAL TABLE alias_fts USING fts5({fts_columns}, "
                "tokenize='trigram')"
            )
        except sqlite3.OperationalError:
            connection.execute(
                f"CREATE VIRTUAL TABLE alias_fts USING fts5({fts_columns})"
            )
        connection.execute(
            """
            INSERT INTO alias_fts(rowid, occ_id, alias_utf8, alias_en,
                                  component_code, workstation_id)
            SELECT rowid, occ_id, alias_utf8, alias_en,
                   component_code, workstation_id FROM aliases
            """
        )
        connection.commit()
    finally:
        connection.close()
