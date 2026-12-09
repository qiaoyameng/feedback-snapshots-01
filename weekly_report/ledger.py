"""只追加的发布记录台账。

语义（对应“旧文件保持原发布记录，一次更正重发不多算”）：

- ``publish``：某一周报版本的首次发布，每个发布号只登记一次；
- ``correction``：一次已批准的更正/补签，用稳定的更正号幂等登记，
  重复提交同一更正不会新增记录；
- ``resend``：同一更正版的重新发送动作，只留痕，不增加发布数或更正数。

旧版工作簿文件一旦写出就不再被本流程改写；其内部“发布记录”表只包含
当时已发生的记录（v1 文件只有首次发布条目）。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional


@dataclass
class LedgerSummary:
    publish_count: int
    correction_count: int
    resend_count: int
    entry_count: int

    def to_dict(self) -> dict[str, int]:
        return {
            "publish_count": self.publish_count,
            "correction_count": self.correction_count,
            "resend_count": self.resend_count,
            "entry_count": self.entry_count,
        }


class ReleaseLedger:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.entries: list[dict[str, Any]] = []
        if self.path.exists():
            with self.path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
            self.entries = list(payload.get("entries", []))

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        payload = {
            "ledger": "weekly-maintenance-release-records",
            "entries": self.entries,
        }
        with tmp_path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp_path, self.path)

    def register_publish(
        self,
        *,
        release_id: str,
        week_id: str,
        edition: str,
        filename: str,
        sha256: str,
        created_at: str,
        summary: dict[str, Any],
        note: str = "",
    ) -> dict[str, Any]:
        """登记首次发布；同一 release_id 重复调用返回原记录，不重复计数。"""
        existing = self._find("publish", release_id=release_id)
        if existing is not None:
            return existing
        entry = {
            "event_type": "publish",
            "release_id": release_id,
            "week_id": week_id,
            "edition": edition,
            "filename": filename,
            "sha256": sha256,
            "created_at": created_at,
            "summary": summary,
            "note": note,
        }
        self.entries.append(entry)
        self._flush()
        return entry

    def register_correction(
        self,
        *,
        correction_id: str,
        corrects_release_id: str,
        signoff_id: str,
        week_id: str,
        edition: str,
        filename: str,
        sha256: str,
        created_at: str,
        summary: dict[str, Any],
        reason: str,
    ) -> dict[str, Any]:
        """登记一次更正重发；同一 correction_id 幂等，不多算一次更正。"""
        existing = self._find("correction", correction_id=correction_id)
        if existing is not None:
            return existing
        entry = {
            "event_type": "correction",
            "correction_id": correction_id,
            "signoff_id": signoff_id,
            "corrects_release_id": corrects_release_id,
            "week_id": week_id,
            "edition": edition,
            "filename": filename,
            "sha256": sha256,
            "created_at": created_at,
            "summary": summary,
            "reason": reason,
        }
        self.entries.append(entry)
        self._flush()
        return entry

    def record_resend(
        self,
        *,
        correction_id: str,
        at: str,
        channel: str = "周报分发群",
        note: str = "",
    ) -> dict[str, Any]:
        """为已登记的更正追加一次重发留痕；不改变发布/更正计数。"""
        if self._find("correction", correction_id=correction_id) is None:
            raise KeyError(f"更正 {correction_id} 尚未登记，不能记录重发")
        entry = {
            "event_type": "resend",
            "correction_id": correction_id,
            "at": at,
            "channel": channel,
            "note": note,
        }
        self.entries.append(entry)
        self._flush()
        return entry

    def _find(self, event_type: str, **key: str) -> Optional[dict[str, Any]]:
        for entry in self.entries:
            if entry.get("event_type") != event_type:
                continue
            if all(entry.get(name) == value for name, value in key.items()):
                return entry
        return None

    def summary(self) -> LedgerSummary:
        publish_ids = {
            entry["release_id"]
            for entry in self.entries
            if entry["event_type"] == "publish"
        }
        correction_ids = {
            entry["correction_id"]
            for entry in self.entries
            if entry["event_type"] == "correction"
        }
        resend_count = sum(
            1 for entry in self.entries if entry["event_type"] == "resend"
        )
        return LedgerSummary(
            publish_count=len(publish_ids),
            correction_count=len(correction_ids),
            resend_count=resend_count,
            entry_count=len(self.entries),
        )

    def embedded_rows(self) -> list[dict[str, Any]]:
        """供工作簿“发布记录”表使用的业务字段行（不含文件哈希）。"""
        rows: list[dict[str, Any]] = []
        for entry in self.entries:
            if entry["event_type"] == "publish":
                rows.append(
                    {
                        "record_id": entry["release_id"],
                        "event": "首次发布",
                        "linked": "—",
                        "edition": entry["edition"],
                        "filename": entry["filename"],
                        "at": entry["created_at"],
                        "detail": entry.get("note", ""),
                    }
                )
            elif entry["event_type"] == "correction":
                rows.append(
                    {
                        "record_id": entry["correction_id"],
                        "event": "更正补签重发",
                        "linked": entry["corrects_release_id"],
                        "edition": entry["edition"],
                        "filename": entry["filename"],
                        "at": entry["created_at"],
                        "detail": entry.get("reason", ""),
                    }
                )
            else:
                rows.append(
                    {
                        "record_id": entry["correction_id"],
                        "event": "更正版重发留痕",
                        "linked": entry["correction_id"],
                        "edition": "—",
                        "filename": "—",
                        "at": entry["at"],
                        "detail": (
                            f"渠道：{entry.get('channel', '')}；{entry.get('note', '')}"
                        ),
                    }
                )
        return rows
