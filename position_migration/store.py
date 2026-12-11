"""Durable state storage for the migration ledger."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Mapping, Optional


class StateStore:
    """Abstract key/state store used by :class:`MigrationGateway`."""

    def read(self) -> Optional[dict]:
        raise NotImplementedError

    def write(self, state: Mapping[str, Any]) -> None:
        raise NotImplementedError


class MemoryStore(StateStore):
    """In-process store (the default; useful for short-lived tests)."""

    def __init__(self, state: Optional[Mapping[str, Any]] = None) -> None:
        self._state: Optional[dict] = dict(state) if state is not None else None

    def read(self) -> Optional[dict]:
        return None if self._state is None else json.loads(json.dumps(self._state, ensure_ascii=False))

    def write(self, state: Mapping[str, Any]) -> None:
        self._state = json.loads(json.dumps(dict(state), ensure_ascii=False))


class JsonFileStore(StateStore):
    """JSON file store with atomic replacement and crash-safe writes."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def read(self) -> Optional[dict]:
        if not self.path.exists():
            return None
        with self.path.open("r", encoding="utf-8") as handle:
            return json.load(handle)

    def write(self, state: Mapping[str, Any]) -> None:
        payload = json.dumps(dict(state), ensure_ascii=False, indent=2, sort_keys=False)
        directory = str(self.path.parent) or "."
        fd, temporary_name = tempfile.mkstemp(prefix=f".{self.path.name}.", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_name, self.path)
        except BaseException:
            try:
                os.unlink(temporary_name)
            except OSError:
                pass
            raise

    def path_text(self) -> str:
        return str(self.path)
