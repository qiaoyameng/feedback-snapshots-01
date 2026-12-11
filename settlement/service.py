"""结算发布领域服务。

把“签单 → 双通道转换 → 不可变出件 → 发布单 → 官方指针 → 恢复/领用”
串成一条有状态但可重放的流水线。

核心不变量（对应任务叙述）：

1. 机器通道与兼容文本通道分别判定成功；机器成功不会自动把版本列为正式。
2. 发布是双通完整 + 校验通过后的一次性原子指针切换，读者永远拿到完整版本。
3. 转换复用键为 ``通道|原件号|源修订号|出口规则版次``；
   源修订或规则版次变化都会产生新的出件，旧记录不能跨修订充证据。
4. 每次转换/恢复都留下带 reused/converted/regenerated 出处的决策与报告。
5. 单条损坏只使对应新发布进入待核，不影响已发布版本与其他出件。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

import cattrs

from .contracts import FieldNotExportable, get_text_contract
from .legacy import LegacyImportError, read_legacy_text
from .model import (
    MachineRecord,
    SignatureSheet,
    SourceItem,
    decode_machine_bundle,
    decode_machine_record,
    encode_machine_bundle,
    encode_machine_record,
    make_machine_converter,
)
from .store import (
    Artifact,
    ArtifactStore,
    BlobDownload,
    ConversionFailure,
    now_iso,
)

STATE_PENDING = "pending"
STATE_PENDING_VERIFICATION = "pending_verification"
STATE_PUBLISHED = "published"

STATE_LABELS = {
    STATE_PENDING: "待发布",
    STATE_PENDING_VERIFICATION: "待核",
    STATE_PUBLISHED: "正式发布",
}


class SettlementError(RuntimeError):
    """结算流水线通用错误。"""


class InvalidSourceItem(SettlementError):
    """源条目不合法。"""


class ReleaseNotReady(SettlementError):
    """发布门未通过（通道不完整或校验和/回读失败）。"""

    def __init__(self, release_id: str, problems: list[str]) -> None:
        self.release_id = release_id
        self.problems = problems
        super().__init__(
            f"发布 {release_id} 未通过发布门: {'; '.join(problems)}"
        )


def cache_key(
    channel: str, item_id: str, revision: str, rule_version: str
) -> str:
    return f"{channel}|{item_id}|{revision}|{rule_version}"


@dataclass
class ChannelDecision:
    channel: str
    status: str  # reused | converted | failed
    rule_version: str
    key: str
    artifact_id: str | None = None
    failure_id: str | None = None
    line: str | None = None
    error_code: str | None = None
    converter_invoked: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "status": self.status,
            "rule_version": self.rule_version,
            "key": self.key,
            "artifact_id": self.artifact_id,
            "failure_id": self.failure_id,
            "line": self.line,
            "error_code": self.error_code,
            "converter_invoked": self.converter_invoked,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ChannelDecision:
        return cls(**data)


@dataclass
class ItemDecision:
    item_id: str
    source_revision: str
    changed_in_sheet: bool
    machine: ChannelDecision
    text: ChannelDecision

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "source_revision": self.source_revision,
            "changed_in_sheet": self.changed_in_sheet,
            "machine": self.machine.to_dict(),
            "text": self.text.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ItemDecision:
        return cls(
            item_id=data["item_id"],
            source_revision=data["source_revision"],
            changed_in_sheet=data["changed_in_sheet"],
            machine=ChannelDecision.from_dict(data["machine"]),
            text=ChannelDecision.from_dict(data["text"]),
        )


@dataclass
class Run:
    run_id: str
    release_id: str
    sheet_id: str
    created_at: str
    state: str
    machine_rule_version: str
    text_contract_version: str
    decisions: list[ItemDecision]
    machine_bundle_artifact_id: str | None
    text_bundle_artifact_id: str | None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Run:
        return cls(
            run_id=data["run_id"],
            release_id=data["release_id"],
            sheet_id=data["sheet_id"],
            created_at=data["created_at"],
            state=data["state"],
            machine_rule_version=data["machine_rule_version"],
            text_contract_version=data["text_contract_version"],
            decisions=[ItemDecision.from_dict(row) for row in data["decisions"]],
            machine_bundle_artifact_id=data.get("machine_bundle_artifact_id"),
            text_bundle_artifact_id=data.get("text_bundle_artifact_id"),
        )

    def decision_for(self, item_id: str) -> ItemDecision:
        for decision in self.decisions:
            if decision.item_id == item_id:
                return decision
        raise KeyError(f"运行 {self.run_id} 不含条目 {item_id}")


@dataclass
class ReleaseView:
    data: dict[str, Any]

    @property
    def release_id(self) -> str:
        return self.data["release_id"]

    @property
    def state(self) -> str:
        return self.data["state"]

    @property
    def state_label(self) -> str:
        return STATE_LABELS.get(self.state, self.state)

    @property
    def current_run_id(self) -> str | None:
        return self.data.get("current_run_id")

    @property
    def item_refs(self) -> list[dict[str, Any]]:
        return self.data["items"]

    @property
    def machine_bundle_artifact_id(self) -> str | None:
        return self.data.get("machine_bundle_artifact_id")

    @property
    def text_bundle_artifact_id(self) -> str | None:
        return self.data.get("text_bundle_artifact_id")


@dataclass
class ItemReadback:
    release_or_run: str
    item_id: str
    source_revision: str
    channel: str
    rule_version: str
    status: str
    line: str | None = None
    artifact_id: str | None = None
    failure_id: str | None = None
    error_code: str | None = None
    message: str | None = None
    source_note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "release_or_run": self.release_or_run,
            "item_id": self.item_id,
            "source_revision": self.source_revision,
            "channel": self.channel,
            "rule_version": self.rule_version,
            "status": self.status,
            "line": self.line,
            "artifact_id": self.artifact_id,
            "failure_id": self.failure_id,
            "error_code": self.error_code,
            "message": self.message,
            "source_note": self.source_note,
        }


@dataclass
class ClaimReceipt:
    claim_id: str
    claimed_at: str
    channel: str
    release_id: str
    artifact_id: str
    sha256: str
    byte_length: int
    claimant: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "claimed_at": self.claimed_at,
            "channel": self.channel,
            "release_id": self.release_id,
            "artifact_id": self.artifact_id,
            "sha256": self.sha256,
            "byte_length": self.byte_length,
            "claimant": self.claimant,
        }


@dataclass
class ClaimedDownload:
    receipt: ClaimReceipt
    download: BlobDownload

    def read_text(self) -> str:
        return self.download.read_text()

    def close(self) -> None:
        self.download.close()

    def __enter__(self) -> ClaimedDownload:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()


@dataclass
class RecoveryEntry:
    scope: str
    channel: str
    item_id: str | None
    source_revision: str | None
    rule_version: str | None
    status: str
    artifact_id: str | None = None
    previous_artifact_id: str | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "channel": self.channel,
            "item_id": self.item_id,
            "source_revision": self.source_revision,
            "rule_version": self.rule_version,
            "status": self.status,
            "artifact_id": self.artifact_id,
            "previous_artifact_id": self.previous_artifact_id,
            "reason": self.reason,
        }


@dataclass
class RecoveryReport:
    release_id: str
    entries: list[RecoveryEntry]
    verified_after: bool

    @property
    def reused(self) -> list[RecoveryEntry]:
        return [entry for entry in self.entries if entry.status == "reused"]

    @property
    def regenerated(self) -> list[RecoveryEntry]:
        return [entry for entry in self.entries if entry.status == "regenerated"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "release_id": self.release_id,
            "created_at": now_iso(),
            "verified_after": self.verified_after,
            "entries": [entry.to_dict() for entry in self.entries],
        }


@dataclass
class ReleaseVerification:
    release_id: str
    ok: bool
    problems: list[str] = field(default_factory=list)


@dataclass
class BoardRelease:
    release_id: str
    state: str
    state_label: str
    current_run_id: str | None
    item_count: int
    machine_ready: bool
    text_ready: bool
    machine_rule_version: str | None
    text_contract_version: str | None
    is_official: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "release_id": self.release_id,
            "state": self.state,
            "state_label": self.state_label,
            "current_run_id": self.current_run_id,
            "item_count": self.item_count,
            "machine_ready": self.machine_ready,
            "text_ready": self.text_ready,
            "machine_rule_version": self.machine_rule_version,
            "text_contract_version": self.text_contract_version,
            "is_official": self.is_official,
        }


@dataclass
class Board:
    official_release_id: str | None
    releases: list[BoardRelease]

    def to_dict(self) -> dict[str, Any]:
        return {
            "official_release_id": self.official_release_id,
            "releases": [row.to_dict() for row in self.releases],
        }

    def get(self, release_id: str) -> BoardRelease:
        for row in self.releases:
            if row.release_id == release_id:
                return row
        raise KeyError(release_id)


class SettlementService:
    """结算发布门面：所有用例的入口。"""

    def __init__(
        self,
        store: ArtifactStore,
        converter: cattrs.Converter | None = None,
    ) -> None:
        self.store = store
        self.converter = converter or make_machine_converter()
        #: 实际执行过编码的调用流水（测试可据此证明未重复转换）。
        self.conversion_log: list[dict[str, str]] = []

    # ------------------------------------------------------------------
    # 签单处理
    # ------------------------------------------------------------------

    def submit_sheet(
        self,
        sheet: SignatureSheet,
        release_id: str,
        run_id: str | None = None,
    ) -> Run:
        run_id = run_id or f"RUN-{uuid.uuid4().hex[:12]}"
        sheet_payload = sheet.to_dict()
        sheet_item_ids = {item.item_id for item in sheet.items}

        with self.store.lock():
            self.store.save_sheet(sheet_payload)
            release = self.store.load_release(release_id)
            if release is None:
                release = {
                    "release_id": release_id,
                    "state": STATE_PENDING,
                    "current_run_id": None,
                    "created_at": now_iso(),
                    "updated_at": now_iso(),
                    "items": [],
                    "machine_bundle_artifact_id": None,
                    "text_bundle_artifact_id": None,
                    "events": [],
                }

            refs_by_id: dict[str, dict[str, Any]] = {
                row["item_id"]: dict(row) for row in release["items"]
            }
            order = [row["item_id"] for row in release["items"]]
            for item in sheet.items:
                refs_by_id[item.item_id] = {
                    "item_id": item.item_id,
                    "amount": item.amount,
                    "note": item.note,
                    "revision": item.revision,
                    "machine_rule_version": sheet.machine_rule_version,
                    "text_contract_version": sheet.text_contract_version,
                    "machine_artifact_id": None,
                    "text_artifact_id": None,
                    "failure_id": None,
                }
                if item.item_id not in order:
                    order.append(item.item_id)

            # 签单声明的出口规则版次作用于整个合并后的发布集合；
            # 未在本单出现的条目沿用其源快照，但规则版次以本单为准，
            # 于是合同换版会让旧文本出件按新键重新产生。
            for item_id in order:
                refs_by_id[item_id]["machine_rule_version"] = (
                    sheet.machine_rule_version
                )
                refs_by_id[item_id]["text_contract_version"] = (
                    sheet.text_contract_version
                )

            index = self.store.read_index()
            decisions: list[ItemDecision] = []
            for item_id in order:
                ref = refs_by_id[item_id]
                source = SourceItem(
                    item_id=ref["item_id"],
                    amount=ref["amount"],
                    note=ref["note"],
                    revision=ref["revision"],
                )
                machine_decision = self._resolve_machine(
                    index, source, sheet.machine_rule_version
                )
                text_decision = self._resolve_text(
                    index, source, sheet.text_contract_version
                )
                decisions.append(
                    ItemDecision(
                        item_id=item_id,
                        source_revision=source.revision,
                        changed_in_sheet=item_id in sheet_item_ids,
                        machine=machine_decision,
                        text=text_decision,
                    )
                )
                ref["machine_artifact_id"] = machine_decision.artifact_id
                ref["text_artifact_id"] = text_decision.artifact_id
                ref["failure_id"] = text_decision.failure_id

            text_complete = all(
                decision.text.status != "failed" for decision in decisions
            )
            machine_complete = all(
                decision.machine.status != "failed" for decision in decisions
            )

            machine_bundle_id = self._build_machine_bundle(
                decisions, sheet.machine_rule_version
            )
            text_bundle_id: str | None = None
            if text_complete and machine_complete:
                text_bundle_id = self._build_text_bundle(
                    decisions, sheet.text_contract_version
                )

            run_payload = {
                "run_id": run_id,
                "release_id": release_id,
                "sheet_id": sheet.sheet_id,
                "created_at": now_iso(),
                "state": "complete" if text_complete and machine_complete else "blocked",
                "machine_rule_version": sheet.machine_rule_version,
                "text_contract_version": sheet.text_contract_version,
                "decisions": [decision.to_dict() for decision in decisions],
                "machine_bundle_artifact_id": machine_bundle_id,
                "text_bundle_artifact_id": text_bundle_id,
            }
            self.store.save_run(run_payload)

            release["items"] = [refs_by_id[item_id] for item_id in order]
            release["current_run_id"] = run_id
            release["machine_bundle_artifact_id"] = machine_bundle_id
            release["text_bundle_artifact_id"] = text_bundle_id
            release["state"] = STATE_PENDING
            release["updated_at"] = now_iso()
            release["events"].append(
                {
                    "at": now_iso(),
                    "type": "submitted",
                    "run_id": run_id,
                    "sheet_id": sheet.sheet_id,
                    "state": run_payload["state"],
                }
            )
            self.store.save_release(release)
            self.store.write_index(index)

            return Run.from_dict(run_payload)

    # ------------------------------------------------------------------
    # 单通道解析与缓存复用
    # ------------------------------------------------------------------

    def _resolve_machine(
        self,
        index: dict[str, Any],
        item: SourceItem,
        rule_version: str,
    ) -> ChannelDecision:
        key = cache_key("machine", item.item_id, item.revision, rule_version)
        cached = self._cached_artifact(index, key)
        if cached is not None:
            return ChannelDecision(
                channel="machine",
                status="reused",
                rule_version=rule_version,
                key=key,
                artifact_id=cached.artifact_id,
            )

        data = encode_machine_record(item.to_machine_record(), self.converter)
        self.conversion_log.append(
            {
                "phase": "conversion",
                "channel": "machine",
                "key": key,
                "item_id": item.item_id,
                "revision": item.revision,
                "rule_version": rule_version,
            }
        )
        artifact = self.store.register_artifact(
            channel="machine",
            kind="item_machine",
            data=data,
            produced_by="conversion",
            item_id=item.item_id,
            source_revision=item.revision,
            rule_version=rule_version,
            extra={"record": item.to_machine_record().chinese_view()},
        )
        index["keys"][key] = {
            "ok": True,
            "artifact_id": artifact.artifact_id,
            "updated_at": now_iso(),
        }
        return ChannelDecision(
            channel="machine",
            status="converted",
            rule_version=rule_version,
            key=key,
            artifact_id=artifact.artifact_id,
            converter_invoked=True,
        )

    def _resolve_text(
        self,
        index: dict[str, Any],
        item: SourceItem,
        rule_version: str,
    ) -> ChannelDecision:
        key = cache_key("text", item.item_id, item.revision, rule_version)
        cached = self._cached_artifact(index, key)
        if cached is not None:
            return ChannelDecision(
                channel="text",
                status="reused",
                rule_version=rule_version,
                key=key,
                artifact_id=cached.artifact_id,
                line=cached.line,
            )

        contract = get_text_contract(rule_version)
        try:
            line = contract.encode_line(item.item_id, item.amount, item.note)
        except FieldNotExportable as exc:
            failure = ConversionFailure(
                failure_id=f"fail_{uuid.uuid4().hex[:12]}",
                channel="text",
                item_id=item.item_id,
                source_revision=item.revision,
                rule_version=rule_version,
                error_code=exc.code,
                message=str(exc),
                created_at=now_iso(),
                source_note=item.note,
            )
            self.store.save_failure(failure)
            index["keys"][key] = {
                "ok": False,
                "failure_id": failure.failure_id,
                "error_code": exc.code,
                "updated_at": now_iso(),
            }
            return ChannelDecision(
                channel="text",
                status="failed",
                rule_version=rule_version,
                key=key,
                failure_id=failure.failure_id,
                error_code=exc.code,
            )

        self.conversion_log.append(
            {
                "phase": "conversion",
                "channel": "text",
                "key": key,
                "item_id": item.item_id,
                "revision": item.revision,
                "rule_version": rule_version,
            }
        )
        artifact = self.store.register_artifact(
            channel="text",
            kind="item_text",
            data=line.encode("utf-8"),
            produced_by="conversion",
            item_id=item.item_id,
            source_revision=item.revision,
            rule_version=rule_version,
            line=line,
        )
        index["keys"][key] = {
            "ok": True,
            "artifact_id": artifact.artifact_id,
            "updated_at": now_iso(),
        }
        return ChannelDecision(
            channel="text",
            status="converted",
            rule_version=rule_version,
            key=key,
            artifact_id=artifact.artifact_id,
            line=line,
            converter_invoked=True,
        )

    def _cached_artifact(
        self, index: dict[str, Any], key: str
    ) -> Artifact | None:
        entry = index["keys"].get(key)
        if not entry or not entry.get("ok") or not entry.get("artifact_id"):
            return None
        artifact_id = entry["artifact_id"]
        if not self.store.artifact_file_exists(artifact_id):
            return None
        artifact = self.store.load_artifact(artifact_id)
        if not self.store.verify_artifact(artifact):
            return None
        return artifact

    def _build_machine_bundle(
        self, decisions: list[ItemDecision], rule_version: str
    ) -> str:
        records: list[MachineRecord] = []
        for decision in decisions:
            artifact_id = decision.machine.artifact_id
            if artifact_id is None:
                raise SettlementError("机器通道缺少出件，无法组装机器成品")
            artifact = self.store.load_artifact(artifact_id)
            records.append(
                decode_machine_record(
                    self.store.read_blob(artifact.sha256), self.converter
                )
            )
        data = encode_machine_bundle(records, self.converter)
        bundle = self.store.register_artifact(
            channel="machine",
            kind="bundle_machine",
            data=data,
            produced_by="conversion",
            rule_version=rule_version,
            extra={"item_count": len(records)},
        )
        return bundle.artifact_id

    def _build_text_bundle(
        self, decisions: list[ItemDecision], rule_version: str
    ) -> str:
        lines = [
            decision.text.line
            or self.store.load_artifact(decision.text.artifact_id).line
            for decision in decisions
        ]
        contract = get_text_contract(rule_version)
        document = contract.render_document([line for line in lines if line is not None])
        bundle = self.store.register_artifact(
            channel="text",
            kind="bundle_text",
            data=document.encode("utf-8"),
            produced_by="conversion",
            rule_version=rule_version,
            extra={
                "line_count": len(decisions),
                "trailing_newline": contract.trailing_newline,
            },
        )
        return bundle.artifact_id

    # ------------------------------------------------------------------
    # 发布门与官方入口
    # ------------------------------------------------------------------

    def inspect_release(self, release_id: str) -> ReleaseVerification:
        release = self.store.load_release(release_id)
        if release is None:
            raise KeyError(f"发布单不存在: {release_id}")
        return self._inspect_release_dict(release)

    def _inspect_release_dict(self, release: dict[str, Any]) -> ReleaseVerification:
        release_id = release["release_id"]
        problems: list[str] = []

        for ref in release["items"]:
            for channel, field_name in (
                ("machine", "machine_artifact_id"),
                ("text", "text_artifact_id"),
            ):
                artifact_id = ref.get(field_name)
                if not artifact_id:
                    if channel == "text" and ref.get("failure_id"):
                        problems.append(
                            f"{ref['item_id']} 兼容通道存在未解决失败 "
                            f"{ref['failure_id']}（{ref.get('text_contract_version')}）"
                        )
                    else:
                        problems.append(f"{ref['item_id']} 缺少 {channel} 单条出件")
                    continue
                artifact = self.store.load_artifact(artifact_id)
                if not self.store.verify_artifact(artifact):
                    problems.append(
                        f"{ref['item_id']} 的 {channel} 出件校验和损坏或缺失: "
                        f"{artifact_id}"
                    )

        for channel, field_name in (
            ("machine", "machine_bundle_artifact_id"),
            ("text", "text_bundle_artifact_id"),
        ):
            bundle_id = release.get(field_name)
            if not bundle_id:
                problems.append(f"缺少 {channel} 整包成品")
                continue
            artifact = self.store.load_artifact(bundle_id)
            if not self.store.verify_artifact(artifact):
                problems.append(
                    f"{channel} 整包成品校验和损坏或缺失: {bundle_id}"
                )

        machine_bundle_id = release.get("machine_bundle_artifact_id")
        if machine_bundle_id and not any(
            "machine 整包成品校验和" in problem for problem in problems
        ):
            try:
                artifact = self.store.load_artifact(machine_bundle_id)
                records = decode_machine_bundle(
                    self.store.read_blob(artifact.sha256), self.converter
                )
                expected = [
                    (ref["item_id"], ref["amount"], ref["note"])
                    for ref in release["items"]
                ]
                actual = [
                    (record.record_id, record.amount, record.note)
                    for record in records
                ]
                if actual != expected:
                    problems.append("机器整包回读内容与发布条目顺序/内容不一致")
            except Exception as exc:  # noqa: BLE001 - 发布门需要收拢所有回读错误
                problems.append(f"机器整包无法经 cattrs 回读: {exc}")

        text_bundle_id = release.get("text_bundle_artifact_id")
        if text_bundle_id and not any(
            "text 整包成品校验和" in problem for problem in problems
        ):
            try:
                artifact = self.store.load_artifact(text_bundle_id)
                text = self.store.read_blob(artifact.sha256).decode("utf-8")
                parsed = read_legacy_text(text)
                expected = [
                    (ref["item_id"], ref["amount"], ref["note"])
                    for ref in release["items"]
                ]
                actual = [
                    (record.original_id, record.amount, record.note)
                    for record in parsed
                ]
                if actual != expected:
                    problems.append(
                        "兼容文本经旧工具语义回读后与发布条目不一致"
                    )
            except LegacyImportError as exc:
                problems.append(f"兼容文本无法被旧工具直接导回: {exc}")
            except UnicodeDecodeError as exc:
                problems.append(f"兼容文本不是合法 UTF-8: {exc}")

        return ReleaseVerification(release_id, not problems, problems)

    def publish(self, release_id: str) -> ReleaseView:
        with self.store.lock():
            release = self.store.load_release(release_id)
            if release is None:
                raise KeyError(f"发布单不存在: {release_id}")
            verification = self.inspect_release(release_id)
            if not verification.ok:
                release["state"] = STATE_PENDING_VERIFICATION
                release["updated_at"] = now_iso()
                release["events"].append(
                    {
                        "at": now_iso(),
                        "type": "publish_blocked",
                        "problems": verification.problems,
                    }
                )
                self.store.save_release(release)
                raise ReleaseNotReady(release_id, verification.problems)

            release["state"] = STATE_PUBLISHED
            release["updated_at"] = now_iso()
            release["events"].append(
                {
                    "at": now_iso(),
                    "type": "published",
                    "run_id": release.get("current_run_id"),
                }
            )
            self.store.save_release(release)
            self.store.set_official(release_id)
            return ReleaseView(release)

    def official_release_id(self) -> str:
        official = self.store.get_official()
        if official is None:
            raise SettlementError("尚不存在任何正式发布")
        return official["release_id"]

    def get_release(self, release_id: str) -> ReleaseView:
        release = self.store.load_release(release_id)
        if release is None:
            raise KeyError(f"发布单不存在: {release_id}")
        return ReleaseView(release)

    def get_run(self, run_id: str) -> Run:
        return Run.from_dict(self.store.load_run(run_id))

    def board(self) -> Board:
        official = self.store.get_official()
        official_id = official["release_id"] if official else None
        rows: list[BoardRelease] = []
        for release_id in self.store.list_release_ids():
            release = self.store.load_release(release_id)
            assert release is not None
            run = None
            if release.get("current_run_id"):
                run = Run.from_dict(
                    self.store.load_run(release["current_run_id"])
                )
            refs = release["items"]
            machine_ready = bool(release.get("machine_bundle_artifact_id")) and all(
                ref.get("machine_artifact_id") for ref in refs
            )
            text_ready = bool(release.get("text_bundle_artifact_id")) and all(
                ref.get("text_artifact_id") and not ref.get("failure_id")
                for ref in refs
            )
            rows.append(
                BoardRelease(
                    release_id=release_id,
                    state=release["state"],
                    state_label=STATE_LABELS.get(release["state"], release["state"]),
                    current_run_id=release.get("current_run_id"),
                    item_count=len(refs),
                    machine_ready=machine_ready,
                    text_ready=text_ready,
                    machine_rule_version=(
                        refs[0]["machine_rule_version"] if refs else None
                    ),
                    text_contract_version=(
                        refs[0]["text_contract_version"] if refs else None
                    ),
                    is_official=release_id == official_id,
                )
            )
        return Board(official_release_id=official_id, releases=rows)

    # ------------------------------------------------------------------
    # 读取口
    # ------------------------------------------------------------------

    def text_document(self, release_id: str | None = None) -> str:
        rid = release_id or self.official_release_id()
        release = self.get_release(rid)
        bundle_id = release.text_bundle_artifact_id
        if bundle_id is None:
            raise ReleaseNotReady(rid, [f"{rid} 兼容文本整包尚未就绪"])
        artifact = self.store.load_artifact(bundle_id)
        return self.store.read_blob(artifact.sha256).decode("utf-8")

    def machine_records(
        self, release_id: str | None = None
    ) -> list[MachineRecord]:
        rid = release_id or self.official_release_id()
        release = self.get_release(rid)
        bundle_id = release.machine_bundle_artifact_id
        if bundle_id is None:
            raise ReleaseNotReady(rid, [f"{rid} 机器成品尚未就绪"])
        artifact = self.store.load_artifact(bundle_id)
        return decode_machine_bundle(
            self.store.read_blob(artifact.sha256), self.converter
        )

    def machine_record(
        self,
        release_id: str,
        item_id: str,
        revision: str | None = None,
    ) -> MachineRecord:
        release = self.get_release(release_id)
        for ref in release.item_refs:
            if ref["item_id"] == item_id and (
                revision is None or ref["revision"] == revision
            ):
                artifact = self.store.load_artifact(ref["machine_artifact_id"])
                return decode_machine_record(
                    self.store.read_blob(artifact.sha256), self.converter
                )
        raise KeyError(f"{release_id} 找不到机器条目 {item_id}@{revision}")

    def _open_bundle_download(
        self, channel: str, release_id: str | None
    ) -> tuple[Artifact, BlobDownload, str]:
        rid = release_id or self.official_release_id()
        release = self.get_release(rid)
        field_name = (
            "machine_bundle_artifact_id"
            if channel == "machine"
            else "text_bundle_artifact_id"
        )
        bundle_id = release.data.get(field_name)
        if bundle_id is None:
            raise ReleaseNotReady(rid, [f"{rid} {channel} 整包尚未就绪"])
        artifact = self.store.load_artifact(bundle_id)
        return artifact, self.store.open_download(artifact, rid), rid

    def open_text_download(
        self, release_id: str | None = None
    ) -> BlobDownload:
        _, download, _ = self._open_bundle_download("text", release_id)
        return download

    def claim_text_download(
        self,
        release_id: str | None = None,
        claimant: str = "reader",
    ) -> ClaimedDownload:
        artifact, download, rid = self._open_bundle_download("text", release_id)
        receipt = ClaimReceipt(
            claim_id=f"claim_{uuid.uuid4().hex[:12]}",
            claimed_at=now_iso(),
            channel="text",
            release_id=rid,
            artifact_id=artifact.artifact_id,
            sha256=artifact.sha256,
            byte_length=artifact.byte_length,
            claimant=claimant,
        )
        self.store.append_claim(receipt.to_dict())
        return ClaimedDownload(receipt=receipt, download=download)

    def claim_machine_bundle(
        self,
        release_id: str | None = None,
        claimant: str = "reader",
    ) -> ClaimedDownload:
        artifact, download, rid = self._open_bundle_download("machine", release_id)
        receipt = ClaimReceipt(
            claim_id=f"claim_{uuid.uuid4().hex[:12]}",
            claimed_at=now_iso(),
            channel="machine",
            release_id=rid,
            artifact_id=artifact.artifact_id,
            sha256=artifact.sha256,
            byte_length=artifact.byte_length,
            claimant=claimant,
        )
        self.store.append_claim(receipt.to_dict())
        return ClaimedDownload(receipt=receipt, download=download)

    def run_text_readback(self, run_id: str, item_id: str) -> ItemReadback:
        run = self.get_run(run_id)
        decision = run.decision_for(item_id)
        text = decision.text
        if text.status == "failed" and text.failure_id:
            failure = self.store.load_failure(text.failure_id)
            return ItemReadback(
                release_or_run=run_id,
                item_id=item_id,
                source_revision=decision.source_revision,
                channel="text",
                rule_version=text.rule_version,
                status="failed",
                failure_id=failure.failure_id,
                error_code=failure.error_code,
                message=failure.message,
                source_note=failure.source_note,
            )
        artifact = self.store.load_artifact(text.artifact_id)
        return ItemReadback(
            release_or_run=run_id,
            item_id=item_id,
            source_revision=decision.source_revision,
            channel="text",
            rule_version=text.rule_version,
            status=text.status,
            line=text.line or artifact.line,
            artifact_id=artifact.artifact_id,
        )

    def release_text_readbacks(self, release_id: str) -> list[ItemReadback]:
        release = self.get_release(release_id)
        if release.current_run_id is None:
            return []
        run = self.get_run(release.current_run_id)
        return [
            self.run_text_readback(run.run_id, decision.item_id)
            for decision in run.decisions
            if decision.text.channel == "text"
        ]

    def machine_evidence(
        self,
        item_id: str,
        revision: str,
        rule_version: str = "machine-record-v1",
    ) -> Artifact | None:
        """返回该 原件号@源修订@机器规则 的已核出件；没有则 None。

        跨修订的旧机器记录键不同，不能充当新修订已核的证据。
        """

        key = cache_key("machine", item_id, revision, rule_version)
        index = self.store.read_index()
        return self._cached_artifact(index, key)

    # ------------------------------------------------------------------
    # 恢复
    # ------------------------------------------------------------------

    def recover(self, release_id: str) -> RecoveryReport:
        with self.store.lock():
            release = self.store.load_release(release_id)
            if release is None:
                raise KeyError(f"发布单不存在: {release_id}")
            index = self.store.read_index()
            entries: list[RecoveryEntry] = []

            for ref in release["items"]:
                source = SourceItem(
                    item_id=ref["item_id"],
                    amount=ref["amount"],
                    note=ref["note"],
                    revision=ref["revision"],
                )
                for channel in ("machine", "text"):
                    rule_field = (
                        "machine_rule_version"
                        if channel == "machine"
                        else "text_contract_version"
                    )
                    rule_version = ref[rule_field]
                    current_id = ref.get(f"{channel}_artifact_id")
                    entry, new_artifact = self._repair_item_output(
                        index=index,
                        source=source,
                        channel=channel,
                        rule_version=rule_version,
                        current_id=current_id,
                    )
                    entries.append(entry)
                    if new_artifact is not None:
                        ref[f"{channel}_artifact_id"] = new_artifact.artifact_id
                        if channel == "text":
                            ref["failure_id"] = None

            for channel, bundle_field in (
                ("machine", "machine_bundle_artifact_id"),
                ("text", "text_bundle_artifact_id"),
            ):
                entry = self._repair_bundle(channel, release)
                entries.append(entry)

            self.store.write_index(index)
            verification = self._inspect_release_dict(release)

            if release["state"] == STATE_PENDING_VERIFICATION:
                release["state"] = (
                    STATE_PENDING if verification.ok else STATE_PENDING_VERIFICATION
                )
            release["updated_at"] = now_iso()
            release["events"].append(
                {
                    "at": now_iso(),
                    "type": "recovered",
                    "reused": sum(
                        1 for entry in entries if entry.status == "reused"
                    ),
                    "regenerated": sum(
                        1 for entry in entries if entry.status == "regenerated"
                    ),
                    "verified_after": verification.ok,
                }
            )
            self.store.save_release(release)

            report = RecoveryReport(
                release_id=release_id,
                entries=entries,
                verified_after=verification.ok,
            )
            self.store.save_recovery_report(release_id, report.to_dict())
            return report

    def _repair_item_output(
        self,
        *,
        index: dict[str, Any],
        source: SourceItem,
        channel: str,
        rule_version: str,
        current_id: str | None,
    ) -> tuple[RecoveryEntry, Artifact | None]:
        key = cache_key(channel, source.item_id, source.revision, rule_version)
        if current_id and self.store.artifact_file_exists(current_id):
            artifact = self.store.load_artifact(current_id)
            if self.store.verify_artifact(artifact):
                return (
                    RecoveryEntry(
                        scope="item",
                        channel=channel,
                        item_id=source.item_id,
                        source_revision=source.revision,
                        rule_version=rule_version,
                        status="reused",
                        artifact_id=current_id,
                    ),
                    None,
                )
            reason = "checksum_mismatch"
        else:
            reason = "artifact_missing"

        previous_id = current_id
        self.conversion_log.append(
            {
                "phase": "recovery",
                "channel": channel,
                "key": key,
                "item_id": source.item_id,
                "revision": source.revision,
                "rule_version": rule_version,
            }
        )
        if channel == "machine":
            data = encode_machine_record(
                source.to_machine_record(), self.converter
            )
            new_artifact = self.store.register_artifact(
                channel="machine",
                kind="item_machine",
                data=data,
                produced_by="recovery",
                item_id=source.item_id,
                source_revision=source.revision,
                rule_version=rule_version,
            )
        else:
            contract = get_text_contract(rule_version)
            line = contract.encode_line(source.item_id, source.amount, source.note)
            data = line.encode("utf-8")
            new_artifact = self.store.register_artifact(
                channel="text",
                kind="item_text",
                data=data,
                produced_by="recovery",
                item_id=source.item_id,
                source_revision=source.revision,
                rule_version=rule_version,
                line=line,
            )

        index["keys"][key] = {
            "ok": True,
            "artifact_id": new_artifact.artifact_id,
            "updated_at": now_iso(),
            "recovered": True,
        }
        entry = RecoveryEntry(
            scope="item",
            channel=channel,
            item_id=source.item_id,
            source_revision=source.revision,
            rule_version=rule_version,
            status="regenerated",
            artifact_id=new_artifact.artifact_id,
            previous_artifact_id=previous_id,
            reason=reason,
        )
        return entry, new_artifact

    def _repair_bundle(
        self, channel: str, release: dict[str, Any]
    ) -> RecoveryEntry:
        field_name = (
            "machine_bundle_artifact_id"
            if channel == "machine"
            else "text_bundle_artifact_id"
        )
        current_id = release.get(field_name)
        if current_id and self.store.artifact_file_exists(current_id):
            artifact = self.store.load_artifact(current_id)
            if self.store.verify_artifact(artifact):
                return RecoveryEntry(
                    scope="bundle",
                    channel=channel,
                    item_id=None,
                    source_revision=None,
                    rule_version=artifact.rule_version,
                    status="reused",
                    artifact_id=current_id,
                )

        previous_id = current_id
        refs = release["items"]
        if channel == "machine":
            records = [
                decode_machine_record(
                    self.store.read_blob(
                        self.store.load_artifact(ref["machine_artifact_id"]).sha256
                    ),
                    self.converter,
                )
                for ref in refs
            ]
            data = encode_machine_bundle(records, self.converter)
            rule_version = refs[0]["machine_rule_version"] if refs else None
            new_artifact = self.store.register_artifact(
                channel="machine",
                kind="bundle_machine",
                data=data,
                produced_by="recovery",
                rule_version=rule_version,
                extra={"item_count": len(records)},
            )
        else:
            contract_version = refs[0]["text_contract_version"] if refs else None
            contract = get_text_contract(contract_version)
            lines: list[str] = []
            for ref in refs:
                item_artifact = self.store.load_artifact(ref["text_artifact_id"])
                lines.append(
                    item_artifact.line
                    or contract.encode_line(
                        ref["item_id"], ref["amount"], ref["note"]
                    )
                )
            data = contract.render_document(lines).encode("utf-8")
            new_artifact = self.store.register_artifact(
                channel="text",
                kind="bundle_text",
                data=data,
                produced_by="recovery",
                rule_version=contract_version,
                extra={"line_count": len(lines)},
            )

        release[field_name] = new_artifact.artifact_id
        return RecoveryEntry(
            scope="bundle",
            channel=channel,
            item_id=None,
            source_revision=None,
            rule_version=new_artifact.rule_version,
            status="regenerated",
            artifact_id=new_artifact.artifact_id,
            previous_artifact_id=previous_id,
            reason="checksum_mismatch" if previous_id else "bundle_missing",
        )

    def list_recovery_reports(
        self, release_id: str | None = None
    ) -> list[dict[str, Any]]:
        return self.store.list_recovery_reports(release_id)
