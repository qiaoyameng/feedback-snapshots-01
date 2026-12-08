"""Versioned, signed, atomically replaced day-partition publications.

Each UTC day partition is one MessagePack file.  Republishing a day writes a
complete new file to a temporary path and atomically renames it over the old
one, so a reader always sees either the whole old version or the whole new
version — never a half-written mix.  Every published version is signed and
kept under ``history/``; a signed historical view can be reopened later.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from dataclasses import dataclass

import msgpack

DAY_MS = 86_400_000


def day_of(utc_ms: int) -> int:
    return utc_ms // DAY_MS


@dataclass
class DayVersion:
    day: int
    version: int
    sha256: str
    signature: str


class Publisher:
    def __init__(self, out_dir: str, signing_key: bytes):
        self.out_dir = out_dir
        self.key = signing_key
        self.days_dir = os.path.join(out_dir, "days")
        self.history_dir = os.path.join(out_dir, "history")
        os.makedirs(self.days_dir, exist_ok=True)
        os.makedirs(self.history_dir, exist_ok=True)
        self.manifest_path = os.path.join(out_dir, "manifest.json")
        self.manifest: dict[str, dict] = {}
        if os.path.exists(self.manifest_path):
            with open(self.manifest_path) as f:
                self.manifest = json.load(f)

    def _sign(self, digest: str) -> str:
        return hmac.new(self.key, digest.encode(), hashlib.sha256).hexdigest()

    @staticmethod
    def _atomic_write(path: str, data: bytes) -> None:
        tmp = f"{path}.tmp.{os.getpid()}"
        try:
            with open(tmp, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def current_version(self, day: int) -> int:
        entry = self.manifest.get(str(day))
        return entry["version"] if entry else 0

    def publish_day_if_changed(self, day: int, payload: dict) -> DayVersion | None:
        """Publish only when the content differs from the signed current version."""
        data = msgpack.packb(payload, use_bin_type=True)
        digest = hashlib.sha256(data).hexdigest()
        entry = self.manifest.get(str(day))
        if entry and entry["sha256"] == digest:
            return None
        return self._publish_data(day, data, digest)

    def publish_day(self, day: int, payload: dict) -> DayVersion:
        """Atomically publish the next version of one day partition."""
        data = msgpack.packb(payload, use_bin_type=True)
        return self._publish_data(day, data, hashlib.sha256(data).hexdigest())

    def _publish_data(self, day: int, data: bytes, digest: str) -> DayVersion:
        version = self.current_version(day) + 1
        record = {"day": day, "version": version, "sha256": digest}
        record["signature"] = self._sign(digest)

        self._atomic_write(os.path.join(self.history_dir, f"{day}.v{version}.mp"), data)
        self._atomic_write(os.path.join(self.days_dir, f"{day}.mp"), data)
        self.manifest[str(day)] = record
        self._atomic_write(
            self.manifest_path,
            json.dumps(self.manifest, indent=1, sort_keys=True).encode(),
        )
        return DayVersion(day, version, digest, record["signature"])

    def read_day(self, day: int, version: int | None = None) -> dict:
        """Read a day partition; ``version=None`` reads the current one."""
        if version is None:
            path = os.path.join(self.days_dir, f"{day}.mp")
        else:
            path = os.path.join(self.history_dir, f"{day}.v{version}.mp")
        with open(path, "rb") as f:
            return msgpack.unpackb(f.read(), raw=False)

    def reopen(self, day: int, version: int) -> dict:
        """Reopen a signed historical view of a day, verifying its signature."""
        entry = self.manifest.get(str(day))
        known = entry if entry and entry["version"] == version else None
        payload = self.read_day(day, version)
        data = msgpack.packb(payload, use_bin_type=True)
        digest = hashlib.sha256(data).hexdigest()
        if known is not None:
            assert known["sha256"] == digest, "signed day view was tampered"
            assert hmac.compare_digest(known["signature"], self._sign(digest))
        return payload
