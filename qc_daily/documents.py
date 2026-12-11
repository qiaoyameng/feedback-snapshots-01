"""构造场景的全部不可变输入文档，并写入运行目录留痕。

每份输入都是带 ``sha256`` 的 JSON 文件；后续 Huey 任务结果与日报
追溯链只引用这些文档的 id 与哈希，确保“报告能追到输入和交班凭据”。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .core import (
    BATCH_H,
    BATCH_K,
    GROUP_NEW,
    GROUP_OLD,
    INCOMING_ID,
    LINE_R1,
    LINE_R2,
    REPORT_DATE,
    SHIFT_ID,
    SWITCH_ID,
    TICKET_ID,
    TS_FACTS,
    TS_HANDOVER,
    TS_SWITCH,
    TS_TICKET,
    TS_TRIAL_1,
    TS_TRIAL_2,
    TS_TRIAL_H,
    dump_json,
    sha256_obj,
)


@dataclass
class FixtureBundle:
    input_dir: Path
    docs: dict[str, dict[str, Any]] = field(default_factory=dict)
    files: dict[str, Path] = field(default_factory=dict)
    hashes: dict[str, str] = field(default_factory=dict)

    def doc_hash(self, key: str) -> str:
        return self.hashes[key]


def _write(bundle: FixtureBundle, key: str, relative: str,
           doc: dict[str, Any]) -> dict[str, Any]:
    path = bundle.input_dir / relative
    dump_json(path, doc)
    bundle.docs[key] = doc
    bundle.files[key] = path
    bundle.hashes[key] = sha256_obj(doc)
    return doc


def build_fixture_documents(input_dir: str | Path) -> FixtureBundle:
    input_dir = Path(input_dir)
    input_dir.mkdir(parents=True, exist_ok=True)
    bundle = FixtureBundle(input_dir=input_dir)

    # --- 已确认的正式检验事实（旧组 / 批号 K） ---------------------------
    _write(bundle, "fact_k_old_r1", "fact_K_OLD_R1.json", {
        "fact_id": "FACT-K-OLD-R1-20261212",
        "report_date": REPORT_DATE,
        "batch": BATCH_K,
        "group": GROUP_OLD,
        "line": LINE_R1,
        "count": 2,
        "unit": "件",
        "status": "confirmed",
        "source": "质检确认记录 QCR-K-R1-20261212",
        "source_receipt": "QCR-K-R1-20261212",
        "registered_at": TS_FACTS,
        "note": "K 的 R1 已确认 2 件，后续转移票仅指这 2 件。",
    })
    _write(bundle, "fact_k_old_r2", "fact_K_OLD_R2.json", {
        "fact_id": "FACT-K-OLD-R2-20261212",
        "report_date": REPORT_DATE,
        "batch": BATCH_K,
        "group": GROUP_OLD,
        "line": LINE_R2,
        "count": 5,
        "unit": "件",
        "status": "confirmed",
        "source": "质检确认记录 QCR-K-R2-20261212",
        "source_receipt": "QCR-K-R2-20261212",
        "registered_at": TS_FACTS,
        "note": "K 的 R2 已确认 5 件；转移票不涉及 R2。",
    })

    # --- 旧组 K 同覆盖（R1+R2）的两份历史试算输入 -------------------------
    # 两份是不同版次的试算单，同覆盖汇总均为 8（R1 试算 3 + R2 试算 5）。
    _write(bundle, "trial_k_old_01", "trial_K_OLD_full_sheet_01.json", {
        "sheet_id": "TIN-K-OLD-FULL-20261212-01",
        "report_date": REPORT_DATE,
        "edition": "pre-transfer-historical-1",
        "revision": 1,
        "generated_at": TS_TRIAL_1,
        "scope": {"batch": BATCH_K, "group": GROUP_OLD, "lines": [LINE_R1, LINE_R2]},
        "items": [
            {"line": LINE_R1, "count": 3, "basis": "试算初判"},
            {"line": LINE_R2, "count": 5, "basis": "试算初判"},
        ],
        "note": "转移前旧组 K 全范围（R1+R2）第 1 份历史试算。",
    })
    _write(bundle, "trial_k_old_02", "trial_K_OLD_full_sheet_02.json", {
        "sheet_id": "TIN-K-OLD-FULL-20261212-02",
        "report_date": REPORT_DATE,
        "edition": "pre-transfer-adopted",
        "revision": 2,
        "reviewed_by": "试算复核岗",
        "generated_at": TS_TRIAL_2,
        "scope": {"batch": BATCH_K, "group": GROUP_OLD, "lines": [LINE_R1, LINE_R2]},
        "items": [
            {"line": LINE_R1, "count": 3, "basis": "复核后试算"},
            {"line": LINE_R2, "count": 5, "basis": "复核后试算"},
        ],
        "note": "转移前旧组 K 同覆盖的第 2 份历史试算，日报真正采用此版（合计 8）。",
    })

    # --- 新组 5 的试算：来自另一个批号 H，范围不同 -------------------------
    _write(bundle, "trial_h_new_01", "trial_H_NEW_sheet.json", {
        "sheet_id": "TIN-H-NEW-20261212-01",
        "report_date": REPORT_DATE,
        "edition": "batch-H-different-scope",
        "revision": 1,
        "generated_at": TS_TRIAL_H,
        "scope": {"batch": BATCH_H, "group": GROUP_NEW, "lines": ["H-ITEM-1"]},
        "items": [
            {"line": "H-ITEM-1", "count": 5, "basis": "批号 H 试算"},
        ],
        "note": "新组处理的批号 H 试算为 5；与批号 K 的转移范围不同，禁止并入 K 差额。",
    })

    # --- 转移票：确指 K 的 R1=2，排除 R2 ---------------------------------
    ticket = {
        "credential_type": "transfer_ticket",
        "credential_id": TICKET_ID,
        "ticket_id": TICKET_ID,
        "report_date": REPORT_DATE,
        "issued_at": TS_TICKET,
        "issuer": "质检调度台",
        "batch": BATCH_K,
        "line": LINE_R1,
        "quantity": 2,
        "unit": "件",
        "from_group": GROUP_OLD,
        "to_group": GROUP_NEW,
        "involved_lines": [LINE_R1],
        "excluded_lines": [LINE_R2],
        "status": "confirmed",
        "confirmation_ref": "QCR-K-R1-20261212",
        "summary": {
            "scope": "仅批号 K 旧组 R1 的已确认 2 件",
            "explicit_exclusion": "不涉及 R2（5 件留在旧组）",
        },
        "scope_statement": "本转移票确指批号 K 旧组的 R1（已确认 2 件），不涉及 R2。",
    }
    _write(bundle, "transfer_ticket", "transfer_ticket_K_R1.json", ticket)

    # --- 交班单：把已确认 2 件从旧组移给新组 ------------------------------
    handover = {
        "credential_type": "shift_handover_form",
        "credential_id": SHIFT_ID,
        "form_id": SHIFT_ID,
        "report_date": REPORT_DATE,
        "handed_over_at": TS_HANDOVER,
        "from_group": GROUP_OLD,
        "to_group": GROUP_NEW,
        "batch": BATCH_K,
        "line": LINE_R1,
        "quantity": 2,
        "unit": "件",
        "transfer_ticket_id": TICKET_ID,
        "transfer_ticket_sha256": bundle.hashes["transfer_ticket"],
        "confirmed_fact_refs": ["FACT-K-OLD-R1-20261212"],
        "handover_person": "旧组班长 周岭",
        "receiver_person": "新组班长 林新",
        "receiver_switch_passed": False,
        "status": "handed_over_pending_official_switch",
        "summary": {
            "move": "K/R1 已确认 2 件：OLD -> NEW",
            "untouched": "K/R2 的 5 件仍归旧组",
        },
        "statement": "交班单把已确认的 K/R1 两件从旧组移给新组；R2 不在本单。",
    }
    _write(bundle, "handover_form", "handover_SHIFT_20261212_01.json", handover)

    # --- 接收组正式切换确认（晚于交班） -----------------------------------
    switch = {
        "credential_type": "official_switch",
        "credential_id": SWITCH_ID,
        "switch_id": SWITCH_ID,
        "report_date": REPORT_DATE,
        "group": GROUP_NEW,
        "confirmed_at": TS_SWITCH,
        "confirmer": "新组负责人 林新 / 质检值班长 陈确",
        "confirmed": True,
        "credential_refs": [TICKET_ID, SHIFT_ID],
        "statement": "接收组已通过正式切换，按交班单接收 K/R1 两件并启用新版正式归属。",
    }
    _write(bundle, "switch_new", "official_switch_NEW.json", switch)

    # --- 交班系统来件信封（同一次来件，稍后会被晚到重投） -----------------
    incoming = {
        "incoming_id": INCOMING_ID,
        "source": "交班系统投递口",
        "payload_type": "shift_handover",
        "form_id": SHIFT_ID,
        "form_sha256": bundle.hashes["handover_form"],
        "transfer_ticket_id": TICKET_ID,
        "transfer_ticket_sha256": bundle.hashes["transfer_ticket"],
        "content": {
            "batch": BATCH_K,
            "line": LINE_R1,
            "quantity": 2,
            "from_group": GROUP_OLD,
            "to_group": GROUP_NEW,
        },
        "first_received_at": "2026-12-12T14:20:05+08:00",
    }
    _write(bundle, "incoming_envelope", "incoming/IN-20261212-SHIFT-001.json",
           incoming)

    return bundle
