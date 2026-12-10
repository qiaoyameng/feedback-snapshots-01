# GSB1109-PERSONAL-63028 双语校准台 DICOM 部件别名登记 — 交付包

本目录是任务“双语校准台用 DICOM 登记设备部件别名；新目录统一 UTF-8 检索，
签收系统可回到原工作站认可的那一次写入”的完整可复现交付。

> 数据范围声明：包内所有设备、站点、工作站、机构、部件与人员名称均为
> **虚构名称**（如 `MOCKLUMEN`、`苍梧虚构校准站`、`栖霞虚构校准站`、
> `CW-LEGACY-01`、`QX-UTF8-02`、`曜衡/导光/拾波/同衡` 等），不对应任何
> 真实厂商或产品。

## 两类交付物（按任务要求分开）

- **可查的当前 UTF-8 检索结果** → [`current_catalog/`](current_catalog/)
  - `aliases_utf8.json`：9 笔字段发生记录的完整台账（当前 6 笔、历史代次 3 笔），
    每条含 UTF-8 别名、原工作站、样件路径、标签定位、`SpecificCharacterSet`
    声明、有效编码、**实际原字段字节 hex** 与样件 SHA-256。
  - `aliases.csv`：同内容的表格版（UTF-8 BOM，Excel 可直接打开）。
  - `aliases.sqlite`：`aliases` 表 + 索引 + `alias_fts`（trigram 中文子串全文索引）。
  - `search_catalog.py`：**零依赖**查询工具，只用 Python 标准库，可整目录拷走：
    ```sh
    python3 search_catalog.py search 曜衡校准
    python3 search_catalog.py search 同衡校准 --include-history
    python3 search_catalog.py search LIGHT-GUIDE --contains --json
    python3 search_catalog.py list --status current
    ```
  - `search_demo_results.json`：5 组规定查询的实际命中（与预期逐条一致）。
- **能复开的旧站点样件** → [`old_site_samples/`](old_site_samples/)（6 个真实
  Explicit VR Little Endian DICOM 文件，含 Part 10 前导与 `DICM`），按场景分目录：
  - `initial_pair/INIT-CW-LEGACY-01_HD-alias_IR58.dcm` — 初始两笔同显示别名之旧台笔；
  - `old_finished/FIN-CW-LEGACY-01_M2-alias_GB18030.dcm` — 未改旧台成品，子件自带 GB18030；
  - `rename/REN-CW-LEGACY-01_G1-GEN1_original_IR58.dcm` — G-1 改名前**真实原记录**（不可覆盖）；
  - `rename/REN-CW-LEGACY-01_G1-GEN2_renamed_IR58.dcm` — G-1 改名 GEN2（仍在 GB2312 原码位范围）；
  - `head_migration/HEAD-H630-PKG_GEN1_parent-IR58.dcm` — 父声明 GEN1（X 继承 IR58，Y 自带 UTF-8）；
  - `head_migration/HEAD-H630-PKG_GEN2_parent-UTF8.dcm` — 父声明 GEN2（仅 X 重发为 UTF-8，Y 原样）。
- 跨站点对证件 → [`cross_site_samples/initial_pair/INIT-QX-UTF8-02_HD-alias_UTF8.dcm`](cross_site_samples/initial_pair/INIT-QX-UTF8-02_HD-alias_UTF8.dcm)
  （初始两笔同显示别名之新台笔，UTF-8）。
- **证据与对账** → [`evidence/`](evidence/)：
  - [`TRACEABILITY.md`](evidence/TRACEABILITY.md) — 按任务每条要求的逐条对账表（先读这个）；
  - `ledger.json` — 机器可读主台账；`raw_field_bytes.json` — 每字段原始字节证据；
  - `sha256_manifest.txt` — 7 个 DICOM 样件哈希；
  - `verification_report.txt` — 10 项独立校验结果（全部 PASS）。

## 场景不变量（已被自动校验）

1. 初始件两笔同显 `曜衡校准`：旧台 `CW-LEGACY-01` 用
   `ISO_IR 6 + ISO 2022 IR 58`（GB2312 经 `ESC $ ) A` 转义），原字节
   `1b 24 29 41 ea d7 ba e2 d0 a3 d7 bc`；新台 `QX-UTF8-02` 用 `ISO_IR 192`，
   原字节 `e6 9b 9c e8 a1 a1 e6 a0 a1 e5 87 86`。两者分别可查到工作站、样件、字节、声明。
2. 未改旧台成品重新打开后，字段原始字节与建账原件逐字节相同（重复提取 + 哈希核对）。
3. G-1 改名 `导光校准 → 导光定标`，新文字仍在旧台**原登记码位范围 GB2312** 内；
   范围闸门会拒绝越界文字（如含 U+20BB7 的样例）；GEN1/GEN2 共用同一 `RegistrationID`
   与记录链，GEN2 以 `(0043,1008)` 保存 GEN1 文件 SHA-256，原记录保留不动。
4. 父声明 `IR58 → UTF-8` 更新后：无自带声明、依赖父设置的子件 X 解释真正改变
   （旧字节按 UTF-8 严格解码报错），**只要求重发 X**；自带 `ISO_IR 192` 的 Y 不受影响，
   两代字段字节完全相同。X 两代原字节可直接对照（IR58 转义字节 vs UTF-8 字节）。
5. 当前目录查询结果与 SQLite/CSV/JSON 三方一致；全部数据仅含虚构名称。

## 复现与校验

在仓库根目录使用已安装 pydicom 的虚拟环境：

```sh
.venv/bin/python -m gsb63028_registry build     # 确定性重建本目录全部产物
.venv/bin/python -m gsb63028_registry verify    # 重开 7 个样件并执行 10 项校验
.venv/bin/python -m pytest -q tests/test_gsb63028_alias_registry.py
```

用 pydicom 手工复开任意旧台样件：

```python
from pydicom import dcmread
ds = dcmread("deliverables/old_site_samples/rename/REN-CW-LEGACY-01_G1-GEN1_original_IR58.dcm")
ds.decode()
print(ds.StationName, ds.SpecificCharacterSet, ds[0x00431003].value)
# CW-LEGACY-01 ['ISO_IR 6', 'ISO 2022 IR 58'] 导光校准
```

代码与场景规格位于仓库根目录 `gsb63028_registry/`（`spec.py` 为唯一事实源，
`dicom_store.py` 负责写入与原始字节提取，`verify.py` 为独立审计），
pytest 用例位于 `tests/test_gsb63028_alias_registry.py`。
