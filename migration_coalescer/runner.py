"""Run rendered Alembic histories and count real table copies.

Two execution modes are provided:

* :func:`upgrade_inproc` / :func:`downgrade_inproc` drive ``alembic.command``
  inside the verification process (fast, used for differential checkpoints);
* :func:`alembic_subprocess` runs ``python -m alembic`` in a fresh interpreter
  (true process restart semantics for the retry/reopen checks).

Copy counts come from the SQLite statement trace written by the generated
``env.py``: each batch rebuild emits exactly one
``INSERT INTO "_alembic_tmp_<table>" ... SELECT ...`` copy statement plus one
``CREATE TABLE "_alembic_tmp_<table>"``.
"""

from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config


_COPY_INSERT_RE = re.compile(
    r"insert\s+into\s+[\"'`]?_alembic_tmp_[^\"'`\s]+[\"'`]?\s*.*select",
    re.IGNORECASE | re.DOTALL,
)
_TMP_CREATE_RE = re.compile(
    r"create\s+table\s+if\s+not\s+exists\s+[\"'`]?_alembic_tmp_|"
    r"create\s+table\s+[\"'`]?_alembic_tmp_",
    re.IGNORECASE,
)


@dataclass
class StageResult:
    ok: bool
    returncode: int
    stdout: str
    stderr: str
    duration_s: float
    trace_path: Path | None = None
    meter_path: Path | None = None
    copy_inserts: int = 0
    tmp_creates: int = 0
    meter: dict[str, Any] | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "returncode": self.returncode,
            "duration_s": round(self.duration_s, 3),
            "copy_inserts": self.copy_inserts,
            "tmp_creates": self.tmp_creates,
            "meter": self.meter,
            "error": self.error,
            "stderr_tail": (self.stderr or "")[-2000:],
        }


def count_trace(trace_path: Path | str | None) -> tuple[int, int]:
    if not trace_path or not Path(trace_path).exists():
        return 0, 0
    copy_inserts = 0
    tmp_creates = 0
    for line in Path(trace_path).read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if _COPY_INSERT_RE.search(stripped):
            copy_inserts += 1
        if _TMP_CREATE_RE.search(stripped):
            tmp_creates += 1
    return copy_inserts, tmp_creates


def read_meter(meter_path: Path | str | None) -> dict[str, Any] | None:
    import json

    if not meter_path or not Path(meter_path).exists():
        return None
    try:
        return json.loads(Path(meter_path).read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def _artifact_paths(artifacts_dir: Path, name: str) -> tuple[Path, Path]:
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    return artifacts_dir / f"{name}.trace.log", artifacts_dir / f"{name}.meter.json"


def upgrade_inproc(
    ini_path: Path | str,
    revision: str,
    *,
    artifacts_dir: Path | str,
    name: str,
    env_extra: dict[str, str] | None = None,
) -> StageResult:
    return _run_inproc(
        ini_path,
        "upgrade",
        revision,
        artifacts_dir=artifacts_dir,
        name=name,
        env_extra=env_extra,
    )


def downgrade_inproc(
    ini_path: Path | str,
    revision: str,
    *,
    artifacts_dir: Path | str,
    name: str,
    env_extra: dict[str, str] | None = None,
) -> StageResult:
    return _run_inproc(
        ini_path,
        "downgrade",
        revision,
        artifacts_dir=artifacts_dir,
        name=name,
        env_extra=env_extra,
    )


def _run_inproc(
    ini_path: Path | str,
    action: str,
    revision: str,
    *,
    artifacts_dir: Path | str,
    name: str,
    env_extra: dict[str, str] | None,
) -> StageResult:
    trace_path, meter_path = _artifact_paths(Path(artifacts_dir), name)
    for path in (trace_path, meter_path):
        if path.exists():
            path.unlink()

    saved_env: dict[str, str | None] = {}
    env_updates = {
        "COALESCE_SQL_TRACE": str(trace_path),
        "COALESCE_METER": str(meter_path),
    }
    if env_extra:
        env_updates.update(env_extra)
    for key, value in env_updates.items():
        saved_env[key] = os.environ.get(key)
        os.environ[key] = value

    started = time.monotonic()
    stdout_chunks: list[str] = []
    error: str | None = None
    returncode = 0
    try:
        cfg = Config(str(ini_path))
        if action == "upgrade":
            command.upgrade(cfg, revision)
        else:
            command.downgrade(cfg, revision)
    except BaseException as exc:  # noqa: BLE001 - reported as a stage result
        returncode = 1
        error = f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}"
    finally:
        for key, previous in saved_env.items():
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous

    duration = time.monotonic() - started
    copy_inserts, tmp_creates = count_trace(trace_path)
    meter = read_meter(meter_path)
    return StageResult(
        ok=returncode == 0,
        returncode=returncode,
        stdout="\n".join(stdout_chunks),
        stderr=error or "",
        duration_s=duration,
        trace_path=trace_path,
        meter_path=meter_path,
        copy_inserts=copy_inserts,
        tmp_creates=tmp_creates,
        meter=meter,
        error=error,
    )


def alembic_subprocess(
    ini_path: Path | str,
    *args: str,
    artifacts_dir: Path | str | None = None,
    name: str | None = None,
    env_extra: dict[str, str] | None = None,
    timeout: float = 600.0,
) -> StageResult:
    """Run the Alembic CLI in a fresh interpreter process."""

    trace_path: Path | None = None
    meter_path: Path | None = None
    if artifacts_dir is not None and name is not None:
        trace_path, meter_path = _artifact_paths(Path(artifacts_dir), name)
        for path in (trace_path, meter_path):
            if path.exists():
                path.unlink()

    cmd = [sys.executable, "-m", "alembic", "-c", str(ini_path), *args]
    env = os.environ.copy()
    if trace_path is not None:
        env["COALESCE_SQL_TRACE"] = str(trace_path)
    if meter_path is not None:
        env["COALESCE_METER"] = str(meter_path)
    if env_extra:
        env.update(env_extra)

    started = time.monotonic()
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
            check=False,
        )
        duration = time.monotonic() - started
        result = StageResult(
            ok=completed.returncode == 0,
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
            duration_s=duration,
            trace_path=trace_path,
            meter_path=meter_path,
        )
    except subprocess.TimeoutExpired as exc:
        duration = time.monotonic() - started
        result = StageResult(
            ok=False,
            returncode=124,
            stdout=exc.stdout or "",
            stderr=exc.stderr or "",
            duration_s=duration,
            trace_path=trace_path,
            meter_path=meter_path,
            error="subprocess timed out",
        )

    if trace_path is not None:
        result.copy_inserts, result.tmp_creates = count_trace(trace_path)
    if meter_path is not None:
        result.meter = read_meter(meter_path)
    return result


def seed_database(
    db_path: Path | str,
    scenario_seed,
    rows: int,
    *,
    checkpoint_after: bool = True,
) -> None:
    """Seed deterministic rows through a raw SQLite connection."""

    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=60.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        scenario_seed(conn, rows)
        conn.commit()
        if checkpoint_after:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def table_exists(db_path: Path | str, table: str) -> bool:
    conn = sqlite3.connect(str(db_path))
    try:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            is not None
        )
    finally:
        conn.close()


def list_tables(db_path: Path | str) -> list[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        return [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall()
        ]
    finally:
        conn.close()


def alembic_version(db_path: Path | str) -> str | None:
    conn = sqlite3.connect(str(db_path))
    try:
        try:
            row = conn.execute(
                "SELECT version_num FROM alembic_version"
            ).fetchall()
        except sqlite3.Error:
            return None
        return ",".join(r[0] for r in row)
    finally:
        conn.close()
