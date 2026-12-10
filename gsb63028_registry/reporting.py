"""Render the human-readable traceability report and hash manifest."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import spec


def _scs_text(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(repr(v) for v in value) + "]"
    return repr(value)


def _hex_cell(row: dict[str, Any]) -> str:
    return f"`{row['raw_field_hex']}`"


def write_sha256_manifest(ledger: dict[str, Any], path: Path) -> None:
    lines = ["# SHA-256 manifest of delivered DICOM samples", ""]
    for art in ledger["artifacts"]:
        lines.append(f"{art['sha256']}  {art['relative_path']}  ({art['size_bytes']} bytes)")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_traceability_markdown(ledger: dict[str, Any], path: Path) -> None:
    rows = ledger["occurrences"]
    by_id = {r["occ_id"]: r for r in rows}
    pair = [by_id[o] for o in ("OCC-01-HD-CW-INIT", "OCC-02-HD-QX-INIT")]
    m2 = by_id["OCC-03-M2-CW-FINISHED"]
    g1_1 = by_id["OCC-04-G1-CW-GEN1-ORIGINAL"]
    g1_2 = by_id["OCC-05-G1-CW-GEN2-RENAMED"]
    x1 = by_id["OCC-06-PKG-X-GEN1-DEPENDENT"]
    y1 = by_id["OCC-07-PKG-Y-GEN1-OWNCHARSET"]
    x2 = by_id["OCC-08-PKG-X-GEN2-RESENT"]
    y2 = by_id["OCC-09-PKG-Y-GEN2-UNCHANGED"]
    migration = ledger["parent_migration"]
    misread = ledger["misread_proof"]
    scope = ledger["scope_guard"]
    demos = ledger["query_demos"]

    out: list[str] = []
    out.append(f"# {spec.SCENARIO_TITLE_ZH} — 溯源与交付说明")
    out.append("")
    out.append(f"场景编号：`{spec.SCENARIO_ID}`")
    out.append("")
    out.append(f"> {spec.FICTIONAL_NOTICE_ZH}")
    out.append("")
    out.append(
        "本报告由 `gsb63028_registry` 依据 `spec.py` 一次性确定性生成；"
        "所有 `.dcm` 样件均由当前仓库的 pydicom 写入，字段字节在写入后重新打开样件、"
        "从原始 `RawDataElement` 提取并与按声明字符集独立计算的期望字节核对。"
    )
    out.append("")

    out.append("## 交付物分工")
    out.append("")
    out.append("- `deliverables/current_catalog/` — **可查的当前 UTF-8 检索结果**：")
    out.append("  - `aliases_utf8.json`（完整台账+查询演示）、`aliases.csv`、`aliases.sqlite`（含 `aliases` 表与可选 FTS5）；")
    out.append("  - `search_catalog.py` 为零依赖查询工具：`python3 search_catalog.py search 曜衡校准`。")
    out.append("- `deliverables/old_site_samples/` — **能复开的旧站点样件**（6 个 DICOM，按场景分子目录），")
    out.append("  覆盖苍梧旧台的初始同显示别名、未改成品、G-1 改名两代与头包两代。")
    out.append("- `deliverables/cross_site_samples/` — 栖霞新台的 UTF-8 初始对证件（第 2 笔同显示别名）。")
    out.append("- `deliverables/evidence/` — 本报告、`ledger.json`、`raw_field_bytes.json`、`sha256_manifest.txt`、`verification_report.txt`。")
    out.append("")

    out.append("## 1. 初始件：两笔同显示别名的四要素分别可查")
    out.append("")
    out.append("两笔写入的解码显示都是 **`曜衡校准`**（NFC 后完全相同），但来自不同原工作站、")
    out.append("不同样件、不同合法字节与不同声明：")
    out.append("")
    out.append("| 要素 | 第 1 笔（旧台） | 第 2 笔（新台） |")
    out.append("| --- | --- | --- |")
    out.append(f"| 记录 ID | `{pair[0]['occ_id']}` | `{pair[1]['occ_id']}` |")
    out.append(f"| 登记号/部件 | `{pair[0]['registration_id']}` / `{pair[0]['component_code']}` | `{pair[1]['registration_id']}` / `{pair[1]['component_code']}` |")
    out.append(f"| 显示别名（解码） | `{pair[0]['decoded_alias']}` | `{pair[1]['decoded_alias']}` |")
    out.append(f"| 原工作站 | `{pair[0]['workstation_id']}`（{pair[0]['site_name_zh']}） | `{pair[1]['workstation_id']}`（{pair[1]['site_name_zh']}） |")
    out.append(f"| 样件（相对 `deliverables/`） | `{pair[0]['artifact_path']}` | `{pair[1]['artifact_path']}` |")
    out.append(f"| 字段定位 | {pair[0]['dicom_locator_human']} | {pair[1]['dicom_locator_human']} |")
    out.append(f"| 声明 (0008,0005) | `{_scs_text(pair[0]['scs_declared'])}` | `{_scs_text(pair[1]['scs_declared'])}` |")
    out.append(f"| 有效 Python 编码 | `{pair[0]['effective_python_encodings']}` | `{pair[1]['effective_python_encodings']}` |")
    out.append(f"| 实际原字段字节 | {_hex_cell(pair[0])} | {_hex_cell(pair[1])} |")
    out.append(f"| 字节数 | {pair[0]['stored_length']} | {pair[1]['stored_length']} |")
    out.append(f"| 样件 SHA-256 | `{pair[0]['artifact_sha256'][:16]}…` | `{pair[1]['artifact_sha256'][:16]}…` |")
    out.append("")
    out.append(
        "旧台字节以 ISO 2022 转义 designation `ESC $ ) A`（`1b 24 29 41`）起始，"
        "后接 GB2312 码位 `ea d7 ba e2 d0 a3 d7 bc`（即“曜衡校准”）；"
        "新台为纯 UTF-8 `e6 9b 9c e8 a1 a1 e6 a0 a1 e5 87 86`。"
        "两套字节都是 DICOM 合法表示，pydicom 按各自声明重开后得到同一显示串。"
    )
    out.append("")

    out.append("## 2. 未改旧台成品：重开后字段字节与原件相同")
    out.append("")
    out.append("以下旧台样件自生成后不再改写；审计在全新进程中重新 `dcmread` 并提取原始字段字节，")
    out.append("与建账时从落盘文件提取的字节、以及按声明独立计算的期望字节三方一致；整文件 SHA-256 见清单。")
    out.append("")
    out.append("| 样件 | 部件/别名 | 自带声明 | 重开提取的原字段字节 | 核对 |")
    out.append("| --- | --- | --- | --- | --- |")
    for occ_id in (
        "OCC-01-HD-CW-INIT",
        "OCC-03-M2-CW-FINISHED",
        "OCC-04-G1-CW-GEN1-ORIGINAL",
        "OCC-06-PKG-X-GEN1-DEPENDENT",
        "OCC-07-PKG-Y-GEN1-OWNCHARSET",
    ):
        r = by_id[occ_id]
        out.append(
            f"| `{r['artifact_path']}` | {r['component_code']} `{r['decoded_alias']}` | "
            f"`{_scs_text(r['scs_declared'])}` | `{r['raw_field_hex']}` | "
            f"{'✅ 一致' if r['raw_matches_expected'] and r['decoded_matches_spec'] else '❌'} |"
        )
    out.append("")
    out.append(
        f"其中子件 M-2（`{m2['component_code']}`）与同头其他子部件不同，**自带 `GB18030` 设置**，"
        f"原字节为 `{m2['raw_field_hex']}`（GB18030/GBK 双字节，无转义）；"
        "它未参与任何改名或父声明更新，仍严格按自己的原字节读出为 `拾波校准`。"
    )
    out.append("")

    out.append("## 3. 部件改名：限原登记码位范围，且保同一条真实原记录")
    out.append("")
    out.append("部件 `CM-H630-G1`（导光校准子件 G-1）的登记链 `CHAIN-REG-630-G1` 保留两代真实写入：")
    out.append("")
    out.append("| 代次 | 别名 | 声明/范围 | 样件 | 实际原字段字节 | 状态 |")
    out.append("| --- | --- | --- | --- | --- | --- |")
    out.append(
        f"| GEN1（真实原记录） | `{g1_1['decoded_alias']}` | `{_scs_text(g1_1['scs_declared'])}` / GB2312 | "
        f"`{g1_1['artifact_path']}` | `{g1_1['raw_field_hex']}` | 永久保留（history） |"
    )
    out.append(
        f"| GEN2（改名） | `{g1_2['decoded_alias']}` | `{_scs_text(g1_2['scs_declared'])}` / GB2312 | "
        f"`{g1_2['artifact_path']}` | `{g1_2['raw_field_hex']}` | 当前（current） |"
    )
    out.append("")
    out.append(
        f"- 范围闸门：旧台只允许原登记码位范围 **{scope['registered_scope']}**。"
        f"改名文字 `导光定标` 全部码位可由 `{scope['codec']}` 编码，闸门放行；"
        f"越界样例 `{spec.OUT_OF_SCOPE_TEXT}`（含 U+{ord('𠮷'):04X}）被拒绝："
        f"`{scope['rejected_out_of_scope']['error'] if scope['rejected_out_of_scope'] else '未触发拒绝'}`"
    )
    out.append(
        "- 同一条真实原记录：GEN2 与 GEN1 共用 `RegistrationID=REG-630-G1` 与同一 `record_chain_id`，"
        f"GEN2 私有标签 `(0043,1008)` 记录 GEN1 整文件 SHA-256 `{g1_2.get('previous_artifact_sha256', '')}`；"
        "GEN1 样件文件不被覆盖、其 SHA-256 与字段字节保持不变。"
    )
    out.append(
        f"- 未改部件对照：M-2 仍按自带 GB18030 读出 `{m2['decoded_alias']}`，"
        "与 G-1 的 GB2312/转义字节互不影响。"
    )
    out.append("")

    out.append("## 4. 父声明更新：只重发真正改变解释的那一处，并对照两代原字节")
    out.append("")
    out.append(
        "校准头 `CM-H630-HD` 的登记包是一个含 `ComponentRegistrationSequence (0043,1007)` 的 DICOM 文件，"
        "两个子件项同显 `同衡校准`：项 X **不带**自己的 `SpecificCharacterSet`（按 PS3.5 7.5.3 继承父声明），"
        "项 Y **自带** `ISO_IR 192`。父声明由 GEN1 的 `ISO_IR 6\\ISO 2022 IR 58` 更新为 GEN2 的 `ISO_IR 192`。"
    )
    out.append("")
    out.append("| 项 | 设置来源 | GEN1 有效编码 / 原字节 | GEN2 有效编码 / 原字节 | 解释是否改变 | 是否需重发 |")
    out.append("| --- | --- | --- | --- | --- | --- |")
    x1_item = migration["items"][0]
    y1_item = migration["items"][1]
    out.append(
        f"| X | 依赖父设置（无项内声明） | `{x1_item['effective_encodings_gen1']}`<br>`{x1_item['raw_bytes_generation_1']}` | "
        f"`{x1_item['effective_encodings_gen2']}`<br>`{x1_item['raw_bytes_generation_2']}` | "
        f"{'是' if x1_item['interpretation_changed'] else '否'} | "
        f"{'**是，仅 X 重发**' if x1_item['required_resend'] else '否'} |"
    )
    out.append(
        f"| Y | 自带 `ISO_IR 192` | `{y1_item['effective_encodings_gen1']}`<br>`{y1_item['raw_bytes_generation_1']}` | "
        f"`{y1_item['effective_encodings_gen2']}`<br>`{y1_item['raw_bytes_generation_2']}` | "
        f"{'是' if y1_item['interpretation_changed'] else '否'} | "
        f"{'是' if y1_item['required_resend'] else '否（字节两代相同）'} |"
    )
    out.append("")
    out.append(
        f"- X 两代原字节对照：GEN1 `{x1['raw_field_hex']}`（IR58 转义+GB2312）"
        f" → GEN2 `{x2['raw_field_hex']}`（UTF-8），字节确实改变，对应一次真正的重发。"
    )
    out.append(
        f"- Y 两代原字节逐字节相同：`{y1['raw_field_hex']}`，无需重发；GEN2 中 X 重发后的 UTF-8 字节与 Y 完全一致，"
        "因此父声明更新后两处都显示相同的 `同衡校准`。"
    )
    out.append(
        f"- 解释改变的独立证据：把 GEN1 的 X 旧字节强行按 GEN2 父声明 UTF-8 严格解码，"
        f"结果为 `{misread['strict_decode_under_gen2_utf8_raises']}`；"
        f"宽松替换渲染为 `{misread['lenient_utf8_rendering']!r}`，而按原声明正确解码为 `{misread['decoded_under_gen1_declaration']!r}`。"
    )
    out.append(
        f"- 影响分析给出的重发集合：`{migration['resend_required']}`（恰好只有 X 的 GEN2 记录）。"
    )
    out.append("")

    out.append("## 5. 当前 UTF-8 检索结果（可查询）")
    out.append("")
    out.append("| 查询 | 含历史 | 命中记录 | 结果 |")
    out.append("| --- | --- | --- | --- |")
    for demo in demos:
        ids = ", ".join(demo["actual_occ_ids"]) or "（无）"
        out.append(
            f"| `{demo['query']}` | {'是' if demo['include_history'] else '否'} | {ids} | "
            f"{'✅ 与预期一致' if demo['passed'] else '❌'} |"
        )
    out.append("")
    out.append("查询方式：")
    out.append("")
    out.append("```sh")
    out.append("cd deliverables/current_catalog")
    out.append("python3 search_catalog.py search 曜衡校准")
    out.append("python3 search_catalog.py search 同衡校准 --include-history --json")
    out.append("sqlite3 aliases.sqlite \"SELECT occ_id, alias_utf8, workstation_id FROM aliases WHERE alias_utf8 LIKE '%校准%';\"")
    out.append("```")
    out.append("")

    out.append("## 6. 复现与独立校验")
    out.append("")
    out.append("```sh")
    out.append("# 在仓库根目录（已安装 pydicom 的 .venv）")
    out.append(".venv/bin/python -m gsb63028_registry build     # 确定性重建全部交付物")
    out.append(".venv/bin/python -m gsb63028_registry verify    # 重开样件并核对全部不变量")
    out.append(".venv/bin/python -m pytest -q tests/test_gsb63028_alias_registry.py")
    out.append("```")
    out.append("")
    out.append("校验覆盖：DICOM 可重开、两笔同显示别名四要素、原始字节三方一致、未改件字节不变、")
    out.append("改名范围闸门与记录链、父声明影响集合（仅 X）、两代字节对照、目录查询结果与虚构名称范围。")
    out.append("")
    out.append("---")
    out.append(spec.FICTIONAL_NOTICE_ZH)
    out.append("")

    path.write_text("\n".join(out), encoding="utf-8")
