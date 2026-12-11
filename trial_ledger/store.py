"""Low-level SQLite connection helpers and canonical hashing."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

from .errors import ValidationError
from .schema import SCHEMA_DDL, SCHEMA_VERSION

DEFAULT_DB_PATH = "trial_ledger.db"
SCENARIO_ID = "GSB1109-PERSONAL-63106"
TRIAL_NAME = "night-analysis"
REQUIRED_AREAS: tuple[str, ...] = ("A", "B")


def utc_now_iso() -> str:
    """Return a second-precision UTC timestamp ending in ``Z``."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def canonical_dumps(value: Any) -> str:
    """Deterministic JSON encoding used for fingerprints."""
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def content_hash(value: Any) -> str:
    """Content fingerprint with an explicit algorithm prefix."""
    return "sha256:" + sha256_hex(canonical_dumps(value))


def hash_short(fingerprint: str, length: int = 12) -> str:
    digest = fingerprint.split(":", 1)[-1]
    return digest[:length]


def new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(6)}"


def normalize_lines(lines: Sequence[Any]) -> list[dict[str, Any]]:
    """Normalize receipt lines into the canonical stored shape.

    A line may be a plain integer amount or a mapping with ``amount``/``value``
    and optional ``line_no``, ``segment_ref``/``ref`` and ``metric``.
    """
    if not isinstance(lines, (list, tuple)) or len(lines) == 0:
        raise ValidationError("at least one input line is required")

    normalized: list[dict[str, Any]] = []
    seen_numbers: set[int] = set()
    for index, raw_line in enumerate(lines, start=1):
        if isinstance(raw_line, bool):
            raise ValidationError("line amounts must be integers, not booleans")
        if isinstance(raw_line, int):
            line: dict[str, Any] = {
                "line_no": index,
                "segment_ref": None,
                "metric": None,
                "amount": raw_line,
            }
        elif isinstance(raw_line, dict):
            amount = raw_line.get("amount", raw_line.get("value"))
            if isinstance(amount, bool) or not isinstance(amount, int):
                raise ValidationError(
                    f"line {index} amount must be an integer, got {amount!r}"
                )
            line_no = int(raw_line.get("line_no", index))
            line = {
                "line_no": line_no,
                "segment_ref": raw_line.get("segment_ref") or raw_line.get("ref"),
                "metric": raw_line.get("metric"),
                "amount": amount,
            }
        else:
            raise ValidationError(f"unsupported line shape at index {index}: {raw_line!r}")
        if line["line_no"] in seen_numbers:
            raise ValidationError(f"duplicate line_no {line['line_no']}")
        seen_numbers.add(line["line_no"])
        normalized.append(line)
    return normalized


class LedgerStore:
    """A thin sqlite3 wrapper with explicit transaction control."""

    def __init__(self, db_path: str | os.PathLike[str]):
        self.path = str(db_path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # autocommit mode: every statement is its own transaction unless an
        # explicit BEGIN is issued via :meth:`transaction`.
        self.conn = sqlite3.connect(self.path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA busy_timeout = 5000")

    def initialize_schema(self) -> None:
        self.conn.executescript(SCHEMA_DDL)
        self.conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
            (SCHEMA_VERSION,),
        )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def fetch_one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, tuple(params)).fetchone()

    def fetch_all(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, tuple(params)).fetchall()

    def close(self) -> None:
        self.conn.close()
