"""数据装载与版本可见性过滤。

所有时间字段在数据文件中均为定宽 ISO 字符串
（日期 ``YYYY-MM-DD``，时刻 ``YYYY-MM-DDTHH:MM:SS``，同一时钟、
不带时区），因此字典序与时间序一致，可直接做截止比较，也保证跨平台
与跨进程的确定性。
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parent
DEFAULT_DATA_DIR = PACKAGE_DIR / "data"
DEFAULT_OUTPUT_DIR = REPO_ROOT / "output"


def read_csv_rows(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return [dict(row) for row in csv.DictReader(handle)]


def load_dataset(data_dir: str | Path | None = None) -> dict[str, Any]:
    """装载演练数据集。

    返回的每个表都是 ``list[dict[str, str]]``，字段名即数据文件表头。
    """
    directory = Path(data_dir) if data_dir is not None else DEFAULT_DATA_DIR
    versions = json.loads(
        (directory / "report_versions.json").read_text(encoding="utf-8")
    )
    dataset: dict[str, Any] = {
        "data_dir": directory,
        "stations": read_csv_rows(directory / "stations.csv"),
        "registrations": read_csv_rows(directory / "registrations.csv"),
        "service_receipts": read_csv_rows(directory / "service_receipts.csv"),
        "eligibility_rules": read_csv_rows(directory / "eligibility_rules.csv"),
        "approval_records": read_csv_rows(directory / "approval_records.csv"),
        "versions": versions,
    }
    _validate_dataset(dataset)
    return dataset


def _validate_dataset(dataset: dict[str, Any]) -> None:
    required = {
        "registrations": [
            "registration_no",
            "business_key",
            "member_id",
            "station_id",
            "stat_date",
            "archived_at",
            "status",
        ],
        "service_receipts": [
            "service_id",
            "member_id",
            "station_id",
            "service_date",
            "receipt_no",
            "issued_at",
            "archived_at",
        ],
        "eligibility_rules": [
            "rule_id",
            "rule_name",
            "applicable_from",
            "published_at",
            "eligibility_basis",
        ],
        "approval_records": [
            "approval_id",
            "member_id",
            "change_type",
            "effective_date",
            "approved_at",
            "archived_at",
        ],
    }
    for table, columns in required.items():
        rows = dataset[table]
        if not rows:
            raise ValueError(f"数据表 {table} 为空")
        missing = [col for col in columns if col not in rows[0]]
        if missing:
            raise ValueError(f"数据表 {table} 缺少列: {missing}")
    for version in dataset["versions"]:
        if "version_id" not in version or "cutoff_at" not in version:
            raise ValueError("report_versions.json 中每个版本必须包含 version_id 与 cutoff_at")


def version_view(dataset: dict[str, Any], version: dict[str, Any]) -> dict[str, Any]:
    """按报表版本截止时刻裁剪出该版本“可见”的全部资料。

    * 登记：``archived_at <= cutoff_at`` 且 ``status == 'valid'``
      （无效/作废登记不构成有效登记）。
    * 服务回执：同样按入档时刻裁剪。
    * 资格规则：``published_at <= cutoff_at``（公布时刻决定版本可见性）。
    * 审批记录：``archived_at <= cutoff_at``（更正入档后才可见）。
    """
    cutoff = version["cutoff_at"]
    return {
        "version": version,
        "registrations": [
            row
            for row in dataset["registrations"]
            if row["archived_at"] <= cutoff and row["status"] == "valid"
        ],
        "service_receipts": [
            row
            for row in dataset["service_receipts"]
            if row["archived_at"] <= cutoff
        ],
        "rules": [
            row
            for row in dataset["eligibility_rules"]
            if row["published_at"] <= cutoff
        ],
        "approvals": [
            row
            for row in dataset["approval_records"]
            if row["archived_at"] <= cutoff
        ],
    }
