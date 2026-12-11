"""把复验样件落成实际成品文件，供人工开箱核对。

输出目录 governance_sample/artifacts/：
- structured/<edition>.json     结构化字典成品
- legacy/<edition>.json         旧数组成品（固定两格）
- legacy/bare_archive.json      只有数组字节、无交接材料的旧档
- attachments/<case>.json       附单三种出件的可读结论
- dossiers/<work_order>.json    限页复验卷回执
- bulk_summary.json             十万条同形记录补签统计
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, is_dataclass
from enum import Enum
from typing import Any

from governance_sample.build_sample import (
    EDITION_1,
    EDITION_2,
    build_bundle,
)
from governance_sample.contract import (
    BareLegacyArchive,
    evaluate_attachment,
    legacy_payload_bytes,
    to_legacy_array,
    to_structured_dict,
)

ARTIFACT_DIR = os.path.join(os.path.dirname(__file__), "artifacts")


def _plain(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, bytes):
        return value.decode("utf-8")
    if is_dataclass(value):
        return {key: _plain(item) for key, item in asdict(value).items()}
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _write(relative_path: str, payload: Any) -> str:
    path = os.path.join(ARTIFACT_DIR, relative_path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(_plain(payload), handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    return path


def main() -> None:
    bundle = build_bundle()
    written: list[str] = []

    for ledger in (bundle.edition1, bundle.edition2):
        written.append(
            _write(f"structured/{ledger.edition}.json", to_structured_dict(ledger))
        )
        written.append(
            _write(f"legacy/{ledger.edition}.json", to_legacy_array(ledger))
        )

    bare = BareLegacyArchive(legacy_payload_bytes(bundle.edition2))
    written.append(
        _write(
            "legacy/bare_archive.json",
            {
                "payload": json.loads(bare.payload_bytes.decode("utf-8")),
                "handover_materials": None,
                "recheck": {
                    doc_id: _plain(bare.recheck(doc_id))
                    for doc_id in ("A", "Z", "B", "C")
                },
            },
        )
    )

    case_names = ("no_attachment", "wrong_attachment", "matched_attachment")
    for name, attachment in zip(case_names, bundle.attachments):
        review = evaluate_attachment(bundle.edition2, attachment)
        written.append(
            _write(
                f"attachments/{name}.json",
                {
                    "attachment": _plain(attachment),
                    "review": _plain(review),
                },
            )
        )

    for work_order, receipt in bundle.dossiers.items():
        written.append(_write(f"dossiers/{work_order}.json", _plain(receipt)))

    written.append(
        _write(
            "bulk_summary.json",
            {
                "total_records": len(bundle.bulk_edition1.documents),
                "source_reads_during_resign": bundle.bulk_reader.read_history,
                "reads_of_b": bundle.bulk_reader.read_count("B"),
                "reads_of_other_records": bundle.bulk_reader.read_count()
                - bundle.bulk_reader.read_count("B"),
                "historical_weight_total": bundle.bulk_edition1.weight_total(),
                "current_weight_total": bundle.bulk_edition2.weight_total(),
                "historical_b_role": bundle.bulk_edition1.document("B").role.value,
                "current_b_role": bundle.bulk_edition2.document("B").role.value,
                "current_b_batch": bundle.bulk_edition2.document("B").batch_id,
            },
        )
    )

    print(f"已写出 {len(written)} 份成品到 {ARTIFACT_DIR}")
    for path in written:
        print("-", os.path.relpath(path, ARTIFACT_DIR))


if __name__ == "__main__":
    main()
