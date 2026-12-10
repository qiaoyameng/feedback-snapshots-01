# GSB1109-PERSONAL-63021 解决方案说明

题目要求把**虚构、无像素**的设备选项从旧 DICOM 私有项迁移到新的治理标准项，并保证两代离线终端各自能读自己的文件；同时实现 creator 归属核查、隐式 VR 来源消歧、未知字节保全、分段批准交集、关联交割闸门、固件授权碰撞处理，以及中断恢复后“两套出口全部核验才发一个成功回执”的归档流程。

本方案是仓库内新增的独立 Python 包 `gsb_dicom_migration/`（不修改 pydicom 源码，pydicom 仅作为 DICOM 读写与独立复读引擎），配套 22 个 pytest 验收测试，并已实际生成全套 DICOM 成品与 JSON 证据于 `artifacts/GSB1109-PERSONAL-63021/`。

## 运行方式

```sh
# 一键：构造样件与设备单 → 模拟“新出口完成后中断” → 恢复 → 双出口核验 → 唯一回执
.venv/bin/python solution.py
.venv/bin/python -m gsb_dicom_migration demo

# 只生成样件/配置
.venv/bin/python -m gsb_dicom_migration build

# 分步归档 / 恢复 / 复核 / 查询
.venv/bin/python -m gsb_dicom_migration run --interrupt-after-new
.venv/bin/python -m gsb_dicom_migration resume
.venv/bin/python -m gsb_dicom_migration verify
.venv/bin/python -m gsb_dicom_migration query jia-doublewrite
.venv/bin/python -m gsb_dicom_migration query license-blocked

# 验收测试（全部 hermetic，使用 tmp_path）
.venv/bin/python -m pytest tests/test_gsb63021_migration.py -q
```

## 代码结构

- `gsb_dicom_migration/tags.py`：标签坐标（`(gggg,xxxx)` 打包/线上小端）、creator 槽位与保留块、TagPath、US/SH/LO/OB 等 VR 编解码。
- `gsb_dicom_migration/stream.py`：自研字节级 DICOM 流解析/序列化树。支持 Implicit/Explicit VR Little Endian、定义/不定长 SQ 与 Item；每个未改叶节点保留原始编码字节 `Leaf.raw`，未改序列保留原 span；按路径改值/插入后重建，未触及元素逐字节复用。
- `gsb_dicom_migration/source.py`：`SourceDocument` 加载来件、切分 meta、按奇数组+`(gggg,00xx)` 形状发现所有 Private Creator（含子序列 Item 内），并以“本来源件声明 + 设备单 VR”解码隐式私有子项。
- `gsb_dicom_migration/model.py`：正式设备单 `SourceMapping`（每个源值的真实 creator、含义、新标准项、允许写回旧选项）、`SegmentSpec`（段自身控制值与真实老版本批准集）、`ControlPolicyEntry`、两版 `AuthorizationVersion`、新库占位 `LibraryPosition`、签收 `WiringDirective`、`RecordSpec`/`ScenarioConfig`（可 JSON 往返）。
- `gsb_dicom_migration/catalog.py`：设备单/新旧终端声明 JSON 持久化、VR hint 组装、`TerminalProfile`（老台既有声明）。
- `gsb_dicom_migration/rules.py`：`evaluate_segment`（从**该段自己来源件**读控制值→解析批准集→校验 creator 归属与设备单可写回边界）、`reconcile_physical_object`（重复实物按批准交集对账）、`evaluate_delivery_gate`（关联段联合交割闸门）、`detect_collision`（旧授权 creator 编号与新库无关属性碰撞）、`build_record_plan`（每记录旧档编辑与状态）。
- `gsb_dicom_migration/writer.py`：旧台出口字节保持写入（`build_legacy_bytes`）与新台出口 pydicom Explicit VR 写入（`standard.py` 定义虚构新标准组 `(0048,xxxx)`、分段双写序列、来源/creator/控制值/批准/对账码与 ≤16 字符 CS 状态码；中文含义以 `ISO_IR 192` UTF-8 写入并回读校验）。
- `gsb_dicom_migration/verify.py`：从**落盘字节**重新解析 + pydicom 独立复读；逐条编辑回读、场景期望回读（度量版本等）、全局“所有未授权叶节点原始字节两两相等/无元素丢失/creator 声明保留”、新档状态与分段来源核对。
- `gsb_dicom_migration/archive.py`：`ArchiveCoordinator` 检查点状态机（INGESTED/PLANNED/NEW_SET_COMPLETE/INTERRUPTED/LEGACY_SET_COMPLETE/RECEIPT_ISSUED）、断点续跑、双出口齐备且哈希复核后才写唯一 `receipt.json`（幂等）、`query_index.json` 与 `run_report.json`。
- `gsb_dicom_migration/scenario.py`：题面世界的权威构造器（11 个无像素虚构隐式 VR 样件 + 全部配置/期望/UID）与 `run_demo`（中断-恢复演示）。
- `tests/test_gsb63021_migration.py`：22 个测试，逐条对应下方映射。

## 题面条款 → 实现与证据

| 题面要求 | 实现 | 测试 / 产物证据 |
| --- | --- | --- |
| 选项从旧私有项迁到新标准项；两代终端各读自己的文件 | 旧出口保留私有项与 creator（Implicit VR）；新出口写 `(0048,xxxx)` 标准项 | `test_jia_full_reopen...`、`test_every_legacy_product...`；`exports/legacy/*.dcm` 与 `exports/new/*.new.dcm` |
| 同一私有组或子序列里厂商可各自登记 creator | 同组槽位 `(0011,0010)=METRIC-A`、`(0011,0011)=METRIC-B`；`(0011,1200)` 两个 Item 内分别声明 `METRIC-A`/`METRIC-C`；甲 `(0021,0010)`、乙 `(0021,0011)` | `test_creator_discovery_odd_groups_and_nested_items`；`archive/run_report.json` |
| 正式设备单给出每个源值的真实 creator、含义、允许写回旧选项 | `device_sheet.json` 的 7 条 `SourceMapping`（含 `real_creator/meaning/new_value/writable_legacy`），规则校验段批准集⊆设备单可写集 | `test_config_json_roundtrip`；`config/device_sheet.json` |
| 来件可能隐式 VR；子项旧字段须结合自己来源件明确；未知部件照留原字节 | 自研流解析 + 来源件 creator 发现 + 设备单 VR hint；未改叶 `raw` 逐字节复用；全局不变量校验 | `test_implicit_private_leaf...`、`test_stream_edit_preserves...`、`test_every_legacy_product...`（每旧档比较 15–28 个叶，0 失配） |
| 两条度量序列版本分别独立读回；另一厂商私有项与非迁移属性继续可读 | `(0011,1000)` 版本=1、`(0011,1100)` 版本=2；嵌套 Item 版本=11/22；`(0013,1001)=CAL-2026-KEEP`；标准 `StudyDescription` 等 | `test_two_metric_sequences_versions_read_back_independently`；`verification_report.json` 中 `metrics-dual` 11 项检查全过 |
| 双写同时给设备段与子配件段设新标准值；甲旧码 4、7 同新值 | 甲两段新值均为 `GSB_HIGH_PERF`；源码设备段 4、配件段 7 | `test_jia_full_reopen_only_delivers_common_code_4`；新档分段序列 |
| 两段真实老版本分别批准 {4} 与 {4,7}；重复声明同一实物，全档重开只交共同批准的 4 | 控制值 `JIA-DEV-FW-3→{4}`、`JIA-ACC-FW-2→{4,7}`（从原件控制叶实读）；按 `PHYS-JIA-OPT-1` 求交集 `{4}`，旧档两处都写 4 | 同上；`run_report.json` 的 `reconciliation.code=4`；`exports/legacy/jia-doublewrite.legacy.dcm` 两叶均读回 4 |
| 乙新标准显示一样，也须从乙自己控制值核查 | 乙控制值 `YI-CTRL-FW-4→{7}`，即使新值同为 `GSB_HIGH_PERF`，旧档写 7、新档 provenance 记 YI-DEVICE/批准[7] | `test_yi_resolved_from_own_control` |
| 另一批两个关联段分别只准 4、7；各段能单独出旧档；同一迁移交割不能发布两份 | 段 `BATCHB-SEG-4/7` 属 `D-ASSOC`（associated_exclusive），单段旧档分别生成并核验 4/7；闸门交集为空→`publishable_joint=false`，不产生联合交割包；新档状态 `BLOCKED_CONFLICT` 但保留各自来源 | `test_associated_batch_standalone_ok_but_joint_delivery_blocked`、`test_delivery_gate_pure_rule`；`exports/standalone/*.dcm`；`receipt.json.blocked_deliveries` |
| 换固件后授权两版；旧授权 creator 位置与新库无关设备属性同编号 | `AUTH-V1` 位于 `(0031,0020)=GSB-AUTH-V1`；新库 `new_library_position.dcm` 在同槽位 `(0031,0020)=NEWLIB-DEV`、无关属性 `(0031,2001)`；`AUTH-V2` 位于 `(0035,0010)` | `test_collision_is_identified_against_new_library`；`config/device_sheet.json` 的 `authorizations/library_positions` |
| 签收方只授权用指定的另一个私有位置补接线；至少处理两份同类型不同创建者原件 | 指令唯一接线点 `(0033,1010)=GSB-WIRE-OK`；两份 `GSB-OPT-100` 原件分别由 `JIA-DEVICE`（码4）、`YI-DEVICE`（码7）承载，均产出新旧成品 | `test_auth_cases_process_two_same_model_diff_creators[*]`；`exports/legacy/auth-{jia,yi}.legacy.dcm` |
| 旧出口实际字节让每个子项按老台既有声明读回；不覆盖第三方在两个位置的原有内容 | 保留全部 creator 声明；碰撞区 `(0031,2077)` OB、指定区 `(0033,1001)=TP-HOST-KEEP` 与 `(0033,1002)` OB 逐字节相等；`(0031,0020)` 仍为 `GSB-AUTH-V1`，绝不写入 `NEWLIB-DEV` | 参数化测试中的字节相等断言；`verification_report.json` |
| 迁移中断恢复后，只有两套出口实际完整成品都确认才发一个成功回执 | `run(fault_after="new")` 落 `INTERRUPTED` 且无回执；新协调器 `resume()` 复核新集、补旧集、逐文件重验后写唯一 `receipt.json`（确定性 RCP id，重复 resume 幂等） | `test_interruption_then_resume_produces_exactly_one_receipt`、`test_receipt_requires_both_export_sets`、`test_demo_receipt_is_single_and_complete`；`archive/receipt.json`、`state.json` |
| 许可不够的连同原来件可查；未涉及的其他设备记录不用重写 | `license-blocked`（creator `UNREGISTERED-X` 不在设备单）无任何成品，`query_index.json` 记录原件相对路径+sha256，CLI `query` 可查；`unrelated-01/02` 仅索引，测试前后字节哈希不变 | `test_insufficient_license_record_stays_queryable_with_original`、`test_unrelated_records_are_never_rewritten`；`receipt.json.insufficient_license_records/untouched_records` |
| 所有样件均为无像素虚构设备数据 | 11 个来件全部 Implicit VR LE、含 DICM、Modality=OT、无 PixelData | `test_corpus_has_eleven_pixel_free_implicit_samples` |

## 已执行的验证

- `tests/test_gsb63021_migration.py`：**22 passed**（含端到端 demo、中断恢复、CLI、字节保全、规则纯函数）。
- 对 `artifacts/GSB1109-PERSONAL-63021/` 的 `verify`：14 个成品（7 新档 + 5 旧档 + 2 单独旧档）全部 `ok=true`，见 `archive/verification_report.json`；CLI `verify` 输出 `All products verified.`。
- `.feedback/README.md` 指定基线命令 `pytest tests/test_dataset.py tests/test_filereader.py tests/test_fileset.py -k 'not constrained_to_fileset_root'`：**504 passed**；6 failed + 1 error 全部是本沙箱禁止网络导致 pydicom 按需下载测试数据失败（如 `MR-SIEMENS-DICOM-WithOverlays.dcm`、`color-px.dcm`、`bad_sequence.dcm`，报 `[Errno 1] Operation not permitted` / `got NoneType`），与本改动无关；在可获取 pydicom-data 或已缓存数据的环境中该基线可按 README 复跑。
- 生成过程无 DICOM VR 长度/字符集告警（UID 全数字、CS≤16、长文本用 LO、中文含义用 UTF-8 字符集）。

## 产物目录（`artifacts/GSB1109-PERSONAL-63021/`）

- `corpus/`：11 个隐式 VR 虚构来件（甲双写、乙自控、关联段 4/7、两份 GSB-OPT-100 不同 creator 授权案、双度量序列、新库碰撞样本、2 个无关记录、1 个许可不足记录）。
- `config/device_sheet.json`：设备单 + 控制策略 + 段定义 + 两版授权 + 新库占位 + 签收接线指令；`old_station_profile.json`、`new_terminal_profile.json`：两代终端声明。
- `exports/new/`：7 个新台 Explicit VR 出口（5 个发布范围 + 2 个阻断交割但来源/状态可读）。
- `exports/legacy/`：5 个发布范围旧台字节保持出口；`exports/standalone/`：关联段 4/7 各自的单独旧档。
- `archive/`：`state.json`（检查点）、`query_index.json`（全记录+原件哈希+产品引用）、`receipt.json`（唯一成功回执与双集清单）、`run_report.json`（每段决策/编辑/闸门/对账/全部检查）、`verification_report.json`、`demo_summary.json`。
