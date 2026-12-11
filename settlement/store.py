"""文件支撑的结算出件库。

设计要点（对应“不要半版 / 历史可查 / 损坏隔离”）：

* 二进制出件按 SHA-256 内容寻址，路径永不被正常流程改写或删除，
  因此已经打开的 R1 下载句柄在正式入口切到 R2 后仍能读完。
* 元数据（出件记录、签单、运行、发布单、官方指针、恢复报告）一律
  临时文件 + ``os.replace`` 原子落盘；官方指针是唯一的发布提交点。
* 所有状态变更在 ``state.lock`` 的咨询锁内进行，恢复与重复领用不会
  交错写出半套版本。
* 损坏可以通过校验和发现；恢复时重新产生的出件使用新的 artifact id，
  旧记录保留，历史材料始终可查。
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / (
        f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    )
    try:
        with open(temporary, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise


def atomic_write_json(path: Path, value: Any) -> None:
    data = (
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
    ).encode("utf-8")
    atomic_write_bytes(path, data)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


@dataclass
class Artifact:
    """一份不可变出件（单条机器记录、单条文本行或整包成品）。"""

    artifact_id: str
    channel: str
    kind: str
    sha256: str
    byte_length: int
    created_at: str
    produced_by: str
    item_id: str | None = None
    source_revision: str | None = None
    rule_version: str | None = None
    line: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "channel": self.channel,
            "kind": self.kind,
            "sha256": self.sha256,
            "byte_length": self.byte_length,
            "created_at": self.created_at,
            "produced_by": self.produced_by,
            "item_id": self.item_id,
            "source_revision": self.source_revision,
            "rule_version": self.rule_version,
            "line": self.line,
            "extra": self.extra,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Artifact:
        return cls(
            artifact_id=data["artifact_id"],
            channel=data["channel"],
            kind=data["kind"],
            sha256=data["sha256"],
            byte_length=data["byte_length"],
            created_at=data["created_at"],
            produced_by=data["produced_by"],
            item_id=data.get("item_id"),
            source_revision=data.get("source_revision"),
            rule_version=data.get("rule_version"),
            line=data.get("line"),
            extra=data.get("extra", {}),
        )


@dataclass
class ConversionFailure:
    """某条记录在某个出口通道上的独立失败证据。"""

    failure_id: str
    channel: str
    item_id: str
    source_revision: str
    rule_version: str
    error_code: str
    message: str
    created_at: str
    source_note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "failure_id": self.failure_id,
            "channel": self.channel,
            "item_id": self.item_id,
            "source_revision": self.source_revision,
            "rule_version": self.rule_version,
            "error_code": self.error_code,
            "message": self.message,
            "created_at": self.created_at,
            "source_note": self.source_note,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ConversionFailure:
        return cls(
            failure_id=data["failure_id"],
            channel=data["channel"],
            item_id=data["item_id"],
            source_revision=data["source_revision"],
            rule_version=data["rule_version"],
            error_code=data["error_code"],
            message=data["message"],
            created_at=data["created_at"],
            source_note=data.get("source_note"),
        )


@dataclass
class BlobDownload:
    """一次下载句柄，直接持有不可变 blob 的文件描述。

    官方指针切换不影响已打开的句柄；调用方可以先读一段，
    等正式版切换后再读完，得到的仍是打开时那一版的完整字节。
    """

    artifact_id: str
    release_id: str | None
    digest: str
    path: Path
    _handle: Any = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self._handle = open(self.path, "rb")

    def read(self, size: int = -1) -> bytes:
        return self._handle.read(size)

    def read_bytes(self) -> bytes:
        self._handle.seek(0)
        return self._handle.read()

    def read_text(self, encoding: str = "utf-8") -> str:
        return self.read_bytes().decode(encoding)

    def close(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None

    def __enter__(self) -> BlobDownload:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()


class ArtifactStore:
    """所有结算状态的文件仓库。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        (self.root / "blobs").mkdir(parents=True, exist_ok=True)
        for directory in (
            "artifacts",
            "failures",
            "sheets",
            "runs",
            "releases",
            "recoveries",
            "index",
            "meta",
        ):
            (self.root / directory).mkdir(parents=True, exist_ok=True)
        self._lock_path = self.root / "state.lock"
        self._lock_handle = open(self._lock_path, "a+")
        self._claims_path = self.root / "claims.jsonl"

    def close(self) -> None:
        self._lock_handle.close()

    @contextmanager
    def lock(self) -> Iterator[None]:
        fcntl.flock(self._lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(self._lock_handle.fileno(), fcntl.LOCK_UN)

    # ---------- 内容寻址 blob ----------

    def blob_path(self, digest: str) -> Path:
        return self.root / "blobs" / digest[:2] / digest

    def put_blob(self, data: bytes) -> str:
        digest = sha256_hex(data)
        path = self.blob_path(digest)
        if not path.exists() or path.read_bytes() != data:
            # 正常内容寻址写入；若同摘要路径上的 blob 被损坏，
            # 用正确字节原子修复（恢复流程会走到这里）。
            atomic_write_bytes(path, data, mode=0o644)
        return digest

    def read_blob(self, digest: str) -> bytes:
        return self.blob_path(digest).read_bytes()

    def verify_digest(self, digest: str, expected_length: int | None = None) -> bool:
        path = self.blob_path(digest)
        if not path.is_file():
            return False
        data = path.read_bytes()
        if sha256_hex(data) != digest:
            return False
        return expected_length is None or len(data) == expected_length

    def corrupt_blob(self, digest: str) -> None:
        """测试/演练用：翻转 blob 首字节制造校验和损坏（长度不变）。"""

        path = self.blob_path(digest)
        with open(path, "r+b") as handle:
            first = handle.read(1)
            if not first:
                raise RuntimeError(f"无法损坏空 blob: {digest}")
            handle.seek(0)
            handle.write(bytes([first[0] ^ 0xFF]))

    def open_download(self, artifact: Artifact, release_id: str | None) -> BlobDownload:
        return BlobDownload(
            artifact_id=artifact.artifact_id,
            release_id=release_id,
            digest=artifact.sha256,
            path=self.blob_path(artifact.sha256),
        )

    # ---------- 出件与失败证据 ----------

    def register_artifact(
        self,
        *,
        channel: str,
        kind: str,
        data: bytes,
        produced_by: str,
        item_id: str | None = None,
        source_revision: str | None = None,
        rule_version: str | None = None,
        line: str | None = None,
        extra: dict[str, Any] | None = None,
        artifact_id: str | None = None,
    ) -> Artifact:
        digest = self.put_blob(data)
        artifact = Artifact(
            artifact_id=artifact_id or f"art_{uuid.uuid4().hex[:12]}",
            channel=channel,
            kind=kind,
            sha256=digest,
            byte_length=len(data),
            created_at=now_iso(),
            produced_by=produced_by,
            item_id=item_id,
            source_revision=source_revision,
            rule_version=rule_version,
            line=line,
            extra=extra or {},
        )
        atomic_write_json(
            self.root / "artifacts" / f"{artifact.artifact_id}.json",
            artifact.to_dict(),
        )
        return artifact

    def load_artifact(self, artifact_id: str) -> Artifact:
        return Artifact.from_dict(
            read_json(self.root / "artifacts" / f"{artifact_id}.json")
        )

    def artifact_file_exists(self, artifact_id: str) -> bool:
        return (self.root / "artifacts" / f"{artifact_id}.json").is_file()

    def verify_artifact(self, artifact: Artifact) -> bool:
        if not self.artifact_file_exists(artifact.artifact_id):
            return False
        return self.verify_digest(artifact.sha256, artifact.byte_length)

    def count_artifact_records(self) -> int:
        return len(list((self.root / "artifacts").glob("*.json")))

    def save_failure(self, failure: ConversionFailure) -> ConversionFailure:
        atomic_write_json(
            self.root / "failures" / f"{failure.failure_id}.json",
            failure.to_dict(),
        )
        return failure

    def load_failure(self, failure_id: str) -> ConversionFailure:
        return ConversionFailure.from_dict(
            read_json(self.root / "failures" / f"{failure_id}.json")
        )

    # ---------- 签单 / 运行 / 发布单 ----------

    def save_sheet(self, sheet: dict[str, Any]) -> None:
        atomic_write_json(self.root / "sheets" / f"{sheet['sheet_id']}.json", sheet)

    def load_sheet(self, sheet_id: str) -> dict[str, Any]:
        return read_json(self.root / "sheets" / f"{sheet_id}.json")

    def list_sheet_ids(self) -> list[str]:
        return sorted(path.stem for path in (self.root / "sheets").glob("*.json"))

    def save_run(self, run: dict[str, Any]) -> None:
        atomic_write_json(self.root / "runs" / f"{run['run_id']}.json", run)

    def load_run(self, run_id: str) -> dict[str, Any]:
        return read_json(self.root / "runs" / f"{run_id}.json")

    def list_run_ids(self) -> list[str]:
        return sorted(path.stem for path in (self.root / "runs").glob("*.json"))

    def save_release(self, release: dict[str, Any]) -> None:
        atomic_write_json(
            self.root / "releases" / f"{release['release_id']}.json", release
        )

    def load_release(self, release_id: str) -> dict[str, Any] | None:
        path = self.root / "releases" / f"{release_id}.json"
        if not path.is_file():
            return None
        return read_json(path)

    def list_release_ids(self) -> list[str]:
        return sorted(path.stem for path in (self.root / "releases").glob("*.json"))

    # ---------- 官方指针 ----------

    def set_official(self, release_id: str) -> None:
        atomic_write_json(
            self.root / "official.json",
            {"release_id": release_id, "updated_at": now_iso()},
        )

    def get_official(self) -> dict[str, str] | None:
        path = self.root / "official.json"
        if not path.is_file():
            return None
        return read_json(path)

    # ---------- 转换缓存索引 ----------

    def read_index(self) -> dict[str, Any]:
        path = self.root / "index" / "conversion.json"
        if not path.is_file():
            return {"keys": {}}
        data = read_json(path)
        data.setdefault("keys", {})
        return data

    def write_index(self, index: dict[str, Any]) -> None:
        atomic_write_json(self.root / "index" / "conversion.json", index)

    # ---------- 领用审计 ----------

    def append_claim(self, event: dict[str, Any]) -> None:
        with open(self._claims_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def list_claims(self) -> list[dict[str, Any]]:
        if not self._claims_path.is_file():
            return []
        return [
            json.loads(line)
            for line in self._claims_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    # ---------- 恢复报告 ----------

    def save_recovery_report(
        self, release_id: str, report: dict[str, Any]
    ) -> Path:
        existing = list(
            (self.root / "recoveries").glob(f"{release_id}-*.json")
        )
        sequence = len(existing) + 1
        path = self.root / "recoveries" / f"{release_id}-{sequence:02d}.json"
        atomic_write_json(path, report)
        return path

    def list_recovery_reports(self, release_id: str | None = None) -> list[dict[str, Any]]:
        directory = self.root / "recoveries"
        paths = sorted(directory.glob("*.json"))
        if release_id is not None:
            paths = [path for path in paths if path.name.startswith(f"{release_id}-")]
        return [read_json(path) for path in paths]
