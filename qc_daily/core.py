"""质检日报场景的核心常量与通用工具。

场景编号 GSB1109-PERSONAL-63124：

* 批号 K 的旧组正式账为 R1=2、R2=5（合计 7），同覆盖试算为 8。
* 新组读到的 5 分试算来自另一个批号 H，范围不同，不得并入当前差额或正式计数。
* 转移票 ``XFER-K-R1-...`` 只确指 K 的 R1 两件，不涉及 R2。
* 交班单把已确认的 2 件从旧组移给新组；晚到的同一次来件重投只计一次。
* 接收组正式切换前，现版仍是完整的已发旧日结（旧归属）；下一版两个归属同时有效
  （旧组 5=R2，新组 2=K/R1，合计仍为 7）。
* 转移后两组都缺少同范围可比试算，差额单元格显示“待核”；历史同范围差额与两份
  历史试算必须能按回执重读；报告可追溯到真正采用的试算、输入与交班凭据。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from huey import SqliteHuey

REPORT_DATE = "2026-12-12"
DATE_TAG = "20261212"  # 文件名/回执中使用的紧凑日期标签
QUEUE_NAME = "gsb-qc-daily-63124"
DB_NAME = "quality_huey.db"

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_RUNTIME_DIR = PACKAGE_DIR / "runtime"
DEFAULT_EXPORT_DIR = PACKAGE_DIR / "exports"

# 批号 / 组 / 行项
BATCH_K = "K"
BATCH_H = "H"
GROUP_OLD = "OLD"
GROUP_NEW = "NEW"
LINE_R1 = "R1"
LINE_R2 = "R2"

# 固定回执号——同时也是 Huey 任务 id 与结果存储键，可直接按回执读回。
R_FACT_K_OLD_R1 = "QC-FACT-K-OLD-R1-20261212"
R_FACT_K_OLD_R2 = "QC-FACT-K-OLD-R2-20261212"
R_TRIAL_K_OLD_01 = "QC-TRIAL-K-OLD-20261212-01"
R_TRIAL_K_OLD_02 = "QC-TRIAL-K-OLD-20261212-02"  # 日报真正采用的版次
R_TRIAL_H_NEW_01 = "QC-TRIAL-H-NEW-20261212-01"
R_CRED_XFER = "QC-CRED-XFER-K-R1-20261212-01"
R_CRED_SHIFT = "QC-CRED-SHIFT-20261212-01"
R_INTAKE_SHIFT_1 = "QC-INTAKE-SHIFT-20261212-01"
R_INTAKE_SHIFT_DUP = "QC-INTAKE-SHIFT-20261212-01-REDUP"
R_SWITCH_NEW = "QC-SWITCH-NEW-20261212-01"
R_OFFICIAL_V1 = "QC-OFFICIAL-DAILY-20261212-V1"  # 已发旧日结
R_OFFICIAL_V2 = "QC-OFFICIAL-DAILY-20261212-V2"  # 转移后下一版
R_TRIAL_EXPORT = "QC-TRIAL-EXPORT-20261212"
R_REPORT_V2 = "QC-REPORT-DAILY-20261212-V2"

TICKET_ID = "XFER-K-R1-20261212-01"
SHIFT_ID = "SHIFT-20261212-01"
SWITCH_ID = "SWITCH-NEW-20261212-01"
INCOMING_ID = "IN-20261212-SHIFT-001"

# 差额单元格状态
CELL_PENDING = "difference_pending_verification"  # 差额待核
CELL_LOCKED_HIST = "locked_historical_comparison"  # 历史同范围差额已锁定可重读

# 业务时间线（固定业务时钟，便于复现；Huey 实际执行时间由运行环境记录）
TS_FACTS = "2026-12-12T08:30:00+08:00"
TS_TRIAL_1 = "2026-12-12T09:00:00+08:00"
TS_TRIAL_2 = "2026-12-12T09:05:00+08:00"
TS_TRIAL_H = "2026-12-12T09:10:00+08:00"
TS_V1 = "2026-12-12T10:00:00+08:00"
TS_TICKET = "2026-12-12T14:00:00+08:00"
TS_HANDOVER = "2026-12-12T14:20:00+08:00"
TS_DELIVERY_1 = "2026-12-12T14:20:05+08:00"
TS_DELIVERY_DUP = "2026-12-12T14:21:30+08:00"
TS_WINDOW_READ = "2026-12-12T14:25:00+08:00"
TS_OLD_TRIAL_READ = "2026-12-12T14:27:00+08:00"
TS_SWITCH = "2026-12-12T15:30:00+08:00"
TS_V2 = "2026-12-12T15:40:00+08:00"
TS_TRIAL_EXPORT = "2026-12-12T15:45:00+08:00"
TS_REPORT = "2026-12-12T15:50:00+08:00"


def canonical_json(value: Any) -> str:
    """稳定的规范化 JSON 字符串（键排序、不转义中文、紧凑分隔）。"""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_obj(value: Any) -> str:
    return sha256_text(canonical_json(value))


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def dump_json(path: str | Path, value: Any, *, pretty: bool = True) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if pretty:
        text = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    else:
        text = canonical_json(value)
    path.write_text(text, encoding="utf-8")
    return path


def load_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def make_huey(db_path: str | Path | None = None) -> SqliteHuey:
    """创建使用持久化 SQLite 结果库的真实 Huey 实例。"""
    if db_path is None:
        db_path = DEFAULT_RUNTIME_DIR / DB_NAME
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return SqliteHuey(QUEUE_NAME, results=True, filename=str(db_path))


def read_receipt(db_path: str | Path, receipt_id: str) -> Any:
    """在全新 Huey 实例中按回执号非破坏性读回任务结果（跨进程/跨实例可调用）。"""
    huey = make_huey(db_path)
    try:
        return huey.get(receipt_id, peek=True)
    finally:
        huey.storage.close()


def scope_key(scope: dict[str, Any]) -> str:
    lines = ",".join(scope.get("lines") or [])
    return "%s|%s|%s" % (scope.get("batch"), scope.get("group"), lines)


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


def checks_to_dicts(checks: list[Check]) -> list[dict[str, Any]]:
    return [check.to_dict() for check in checks]
