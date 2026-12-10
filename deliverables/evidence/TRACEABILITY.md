# 双语校准台 DICOM 设备部件别名登记与字符集溯源 — 溯源与交付说明

场景编号：`GSB1109-PERSONAL-63028`

> 本交付物中的设备、站点、工作站、机构与部件名称全部为虚构名称，不对应任何真实厂商、产品或机构。

本报告由 `gsb63028_registry` 依据 `spec.py` 一次性确定性生成；所有 `.dcm` 样件均由当前仓库的 pydicom 写入，字段字节在写入后重新打开样件、从原始 `RawDataElement` 提取并与按声明字符集独立计算的期望字节核对。

## 交付物分工

- `deliverables/current_catalog/` — **可查的当前 UTF-8 检索结果**：
  - `aliases_utf8.json`（完整台账+查询演示）、`aliases.csv`、`aliases.sqlite`（含 `aliases` 表与可选 FTS5）；
  - `search_catalog.py` 为零依赖查询工具：`python3 search_catalog.py search 曜衡校准`。
- `deliverables/old_site_samples/` — **能复开的旧站点样件**（6 个 DICOM，按场景分子目录），
  覆盖苍梧旧台的初始同显示别名、未改成品、G-1 改名两代与头包两代。
- `deliverables/cross_site_samples/` — 栖霞新台的 UTF-8 初始对证件（第 2 笔同显示别名）。
- `deliverables/evidence/` — 本报告、`ledger.json`、`raw_field_bytes.json`、`sha256_manifest.txt`、`verification_report.txt`。

## 1. 初始件：两笔同显示别名的四要素分别可查

两笔写入的解码显示都是 **`曜衡校准`**（NFC 后完全相同），但来自不同原工作站、
不同样件、不同合法字节与不同声明：

| 要素 | 第 1 笔（旧台） | 第 2 笔（新台） |
| --- | --- | --- |
| 记录 ID | `OCC-01-HD-CW-INIT` | `OCC-02-HD-QX-INIT` |
| 登记号/部件 | `REG-630-HD` / `CM-H630-HD` | `REG-630-HD` / `CM-H630-HD` |
| 显示别名（解码） | `曜衡校准` | `曜衡校准` |
| 原工作站 | `CW-LEGACY-01`（苍梧虚构校准站） | `QX-UTF8-02`（栖霞虚构校准站） |
| 样件（相对 `deliverables/`） | `old_site_samples/initial_pair/INIT-CW-LEGACY-01_HD-alias_IR58.dcm` | `cross_site_samples/initial_pair/INIT-QX-UTF8-02_HD-alias_UTF8.dcm` |
| 字段定位 | dataset root -> (0043,1003) ComponentAlias | dataset root -> (0043,1003) ComponentAlias |
| 声明 (0008,0005) | `['ISO_IR 6', 'ISO 2022 IR 58']` | `'ISO_IR 192'` |
| 有效 Python 编码 | `['iso8859', 'iso_ir_58']` | `['UTF8']` |
| 实际原字段字节 | `1b 24 29 41 ea d7 ba e2 d0 a3 d7 bc` | `e6 9b 9c e8 a1 a1 e6 a0 a1 e5 87 86` |
| 字节数 | 12 | 12 |
| 样件 SHA-256 | `3eb0c329f87493f9…` | `bcb1f70f88ff05d1…` |

旧台字节以 ISO 2022 转义 designation `ESC $ ) A`（`1b 24 29 41`）起始，后接 GB2312 码位 `ea d7 ba e2 d0 a3 d7 bc`（即“曜衡校准”）；新台为纯 UTF-8 `e6 9b 9c e8 a1 a1 e6 a0 a1 e5 87 86`。两套字节都是 DICOM 合法表示，pydicom 按各自声明重开后得到同一显示串。

## 2. 未改旧台成品：重开后字段字节与原件相同

以下旧台样件自生成后不再改写；审计在全新进程中重新 `dcmread` 并提取原始字段字节，
与建账时从落盘文件提取的字节、以及按声明独立计算的期望字节三方一致；整文件 SHA-256 见清单。

| 样件 | 部件/别名 | 自带声明 | 重开提取的原字段字节 | 核对 |
| --- | --- | --- | --- | --- |
| `old_site_samples/initial_pair/INIT-CW-LEGACY-01_HD-alias_IR58.dcm` | CM-H630-HD `曜衡校准` | `['ISO_IR 6', 'ISO 2022 IR 58']` | `1b 24 29 41 ea d7 ba e2 d0 a3 d7 bc` | ✅ 一致 |
| `old_site_samples/old_finished/FIN-CW-LEGACY-01_M2-alias_GB18030.dcm` | CM-H630-M2 `拾波校准` | `'GB18030'` | `ca b0 b2 a8 d0 a3 d7 bc` | ✅ 一致 |
| `old_site_samples/rename/REN-CW-LEGACY-01_G1-GEN1_original_IR58.dcm` | CM-H630-G1 `导光校准` | `['ISO_IR 6', 'ISO 2022 IR 58']` | `1b 24 29 41 b5 bc b9 e2 d0 a3 d7 bc` | ✅ 一致 |
| `old_site_samples/head_migration/HEAD-H630-PKG_GEN1_parent-IR58.dcm` | CM-H630-PX `同衡校准` | `['ISO_IR 6', 'ISO 2022 IR 58']` | `1b 24 29 41 cd ac ba e2 d0 a3 d7 bc` | ✅ 一致 |
| `old_site_samples/head_migration/HEAD-H630-PKG_GEN1_parent-IR58.dcm` | CM-H630-PY `同衡校准` | `'ISO_IR 192'` | `e5 90 8c e8 a1 a1 e6 a0 a1 e5 87 86` | ✅ 一致 |

其中子件 M-2（`CM-H630-M2`）与同头其他子部件不同，**自带 `GB18030` 设置**，原字节为 `ca b0 b2 a8 d0 a3 d7 bc`（GB18030/GBK 双字节，无转义）；它未参与任何改名或父声明更新，仍严格按自己的原字节读出为 `拾波校准`。

## 3. 部件改名：限原登记码位范围，且保同一条真实原记录

部件 `CM-H630-G1`（导光校准子件 G-1）的登记链 `CHAIN-REG-630-G1` 保留两代真实写入：

| 代次 | 别名 | 声明/范围 | 样件 | 实际原字段字节 | 状态 |
| --- | --- | --- | --- | --- | --- |
| GEN1（真实原记录） | `导光校准` | `['ISO_IR 6', 'ISO 2022 IR 58']` / GB2312 | `old_site_samples/rename/REN-CW-LEGACY-01_G1-GEN1_original_IR58.dcm` | `1b 24 29 41 b5 bc b9 e2 d0 a3 d7 bc` | 永久保留（history） |
| GEN2（改名） | `导光定标` | `['ISO_IR 6', 'ISO 2022 IR 58']` / GB2312 | `old_site_samples/rename/REN-CW-LEGACY-01_G1-GEN2_renamed_IR58.dcm` | `1b 24 29 41 b5 bc b9 e2 b6 a8 b1 ea` | 当前（current） |

- 范围闸门：旧台只允许原登记码位范围 **GB2312 (ISO 2022 IR 58)**。改名文字 `导光定标` 全部码位可由 `gb2312` 编码，闸门放行；越界样例 `导光𠮷准`（含 U+20BB7）被拒绝：`Alias '导光𠮷准' contains '𠮷' (U+20BB7) outside the originally registered code-point range GB2312 (GB2312 (ISO 2022 IR 58)); old bench refuses the write`
- 同一条真实原记录：GEN2 与 GEN1 共用 `RegistrationID=REG-630-G1` 与同一 `record_chain_id`，GEN2 私有标签 `(0043,1008)` 记录 GEN1 整文件 SHA-256 `f7ff4a0cb87b70a081c560f82be430555821c85f6367837e0356619e3b3cd660`；GEN1 样件文件不被覆盖、其 SHA-256 与字段字节保持不变。
- 未改部件对照：M-2 仍按自带 GB18030 读出 `拾波校准`，与 G-1 的 GB2312/转义字节互不影响。

## 4. 父声明更新：只重发真正改变解释的那一处，并对照两代原字节

校准头 `CM-H630-HD` 的登记包是一个含 `ComponentRegistrationSequence (0043,1007)` 的 DICOM 文件，两个子件项同显 `同衡校准`：项 X **不带**自己的 `SpecificCharacterSet`（按 PS3.5 7.5.3 继承父声明），项 Y **自带** `ISO_IR 192`。父声明由 GEN1 的 `ISO_IR 6\ISO 2022 IR 58` 更新为 GEN2 的 `ISO_IR 192`。

| 项 | 设置来源 | GEN1 有效编码 / 原字节 | GEN2 有效编码 / 原字节 | 解释是否改变 | 是否需重发 |
| --- | --- | --- | --- | --- | --- |
| X | 依赖父设置（无项内声明） | `['iso8859', 'iso_ir_58']`<br>`1b 24 29 41 cd ac ba e2 d0 a3 d7 bc` | `['UTF8']`<br>`e5 90 8c e8 a1 a1 e6 a0 a1 e5 87 86` | 是 | **是，仅 X 重发** |
| Y | 自带 `ISO_IR 192` | `['UTF8']`<br>`e5 90 8c e8 a1 a1 e6 a0 a1 e5 87 86` | `['UTF8']`<br>`e5 90 8c e8 a1 a1 e6 a0 a1 e5 87 86` | 否 | 否（字节两代相同） |

- X 两代原字节对照：GEN1 `1b 24 29 41 cd ac ba e2 d0 a3 d7 bc`（IR58 转义+GB2312） → GEN2 `e5 90 8c e8 a1 a1 e6 a0 a1 e5 87 86`（UTF-8），字节确实改变，对应一次真正的重发。
- Y 两代原字节逐字节相同：`e5 90 8c e8 a1 a1 e6 a0 a1 e5 87 86`，无需重发；GEN2 中 X 重发后的 UTF-8 字节与 Y 完全一致，因此父声明更新后两处都显示相同的 `同衡校准`。
- 解释改变的独立证据：把 GEN1 的 X 旧字节强行按 GEN2 父声明 UTF-8 严格解码，结果为 `ValueError: Found unknown escape sequence in encoded string value`；宽松替换渲染为 `'\x1b$)Aͬ��У\u05fc'`，而按原声明正确解码为 `'同衡校准'`。
- 影响分析给出的重发集合：`['OCC-08-PKG-X-GEN2-RESENT']`（恰好只有 X 的 GEN2 记录）。

## 5. 当前 UTF-8 检索结果（可查询）

| 查询 | 含历史 | 命中记录 | 结果 |
| --- | --- | --- | --- |
| `曜衡校准` | 否 | OCC-01-HD-CW-INIT, OCC-02-HD-QX-INIT | ✅ 与预期一致 |
| `同衡校准` | 否 | OCC-08-PKG-X-GEN2-RESENT, OCC-09-PKG-Y-GEN2-UNCHANGED | ✅ 与预期一致 |
| `导光定标` | 否 | OCC-05-G1-CW-GEN2-RENAMED | ✅ 与预期一致 |
| `导光校准` | 是 | OCC-04-G1-CW-GEN1-ORIGINAL | ✅ 与预期一致 |
| `拾波校准` | 否 | OCC-03-M2-CW-FINISHED | ✅ 与预期一致 |

查询方式：

```sh
cd deliverables/current_catalog
python3 search_catalog.py search 曜衡校准
python3 search_catalog.py search 同衡校准 --include-history --json
sqlite3 aliases.sqlite "SELECT occ_id, alias_utf8, workstation_id FROM aliases WHERE alias_utf8 LIKE '%校准%';"
```

## 6. 复现与独立校验

```sh
# 在仓库根目录（已安装 pydicom 的 .venv）
.venv/bin/python -m gsb63028_registry build     # 确定性重建全部交付物
.venv/bin/python -m gsb63028_registry verify    # 重开样件并核对全部不变量
.venv/bin/python -m pytest -q tests/test_gsb63028_alias_registry.py
```

校验覆盖：DICOM 可重开、两笔同显示别名四要素、原始字节三方一致、未改件字节不变、
改名范围闸门与记录链、父声明影响集合（仅 X）、两代字节对照、目录查询结果与虚构名称范围。

---
本交付物中的设备、站点、工作站、机构与部件名称全部为虚构名称，不对应任何真实厂商、产品或机构。
