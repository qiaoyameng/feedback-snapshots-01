# 设备测量批恢复系统 (`measure_batch`)

本目录在 cattrs 基线仓库中新增了一个零第三方运行时依赖的 Python 包
`src/measure_batch/`（`src` 已在本地虚拟环境的可编辑路径配置中，根目录
`conftest.py` 也会把 `src` 加入 `sys.path`），完整实现 GSB1109-PERSONAL-63129
任务叙述中的恢复不变量，并附带 62 条 pytest 验收用例
`tests/test_measure_batch_spec.py` 与可运行的端到端场景。
`src/` 下另有 `measurement_batch.py`、`batch_ledger.py`、`conversion_registry.py`、
`measurement.py`、`device_measurement.py`、`gsb1109.py` 等同实现别名模块，
方便按不同模块名导入。

## 运行

```sh
.venv/bin/python -m pytest -q -o addopts= tests/test_measure_batch_spec.py
.venv/bin/python -m measure_batch story          # 打印完整恢复场景报告
.venv/bin/python -m measure_batch story --json  # 输出结构化事实
.venv/bin/python -m measure_batch reopen-csv path/to/archive.csv
```

`.feedback/README.md` 中的基线冒烟测试仍全部通过：

```sh
.venv/bin/python -m pytest -q -o addopts= tests/test_errors.py tests/test_factory_hooks.py
```

## 叙述条款与实现对应

| 任务要求 | 实现位置 / 行为 |
| --- | --- |
| 旧温度声明 `S1,10,摄氏`，单位、值、原报告照旧可读 | `BatchLedger.publish_legacy_entry`；`BatchEntry.raw_value/raw_unit/report` 冻结保留，`to_dict()` 原样输出；测试 `TestIngestionGate::test_old_celsius_entry_keeps_unit_value_and_report` |
| 新形状 `value=10`，已签新设备定义按半度记录，成品为 5 | `DeviceDefinition(factor_to_base=0.5, recording_unit="半度")` + HMAC 签名；`BatchLedger.submit_document` 验签后入仓，`10 * 0.5 = 5`；见 `test_signed_new_half_degree_record_finishes_as_five` |
| 两条同形，一条带明确新设备签名 | 带 `SourceProvenance` 且与已注册 `DeviceDefinition` 签名一致 → `WAREHOUSED` |
| 另一条没有来源 | 无 `SourceProvenance` → `PENDING_REVIEW`（原因 `missing_source`），不转换、不出件、原字段不动；`issue_output` 对待核条抛 `SourceRequiredError` |
| 过去重放把已发布旧值改成新单位、把无来源条一起确认 | `replay_batch` 按原件身份键幂等返回既有条目，从不重算/改写；测试 `TestReplayAndIdempotency::test_replay_never_rewrites_published_or_pending` |
| 未知来件明确补齐来源后才能入当前版 | `supplement_source(entry_id, definition=...)` 是唯一入口；未知形状初始原因为 `unknown_incoming_type`；补齐后才 `WAREHOUSED`；重放不能替代补齐 |
| 更新不能偷偷重解释其余已签记录 | 每次采用的转换快照为不可变 `ConversionBinding`（规则、登记版本、因子、定义与签名），挂在条目与 `FinishedOutput` 上；登记变更/中止不回写历史绑定 |
| 不同声明批次并行出件，转换/原版本/签发信息可查 | `FinishedOutput` 携带 `conversion`、`original_version`、`signing`；`lineage(entry_id)` 汇总条目、原件、出件与审计事件；`TestLineageParallelAndAudit::test_parallel_batches_with_different_declarations` 用 8 线程屏障验证 |
| 同一原件重发不会多写 | 身份键 = 显式 `document_id` 或规范化内容 SHA-256；重发只追加 `document_redelivered` 审计事件，业务行/出件不增加 |
| 转换登记变更中止 | `ConversionRegistry.propose_change(...).commit()/abort()`；已提交变更中止后活动指针回退父版本，版本历史保留（旧绑定仍可解析），版本号全局单调不复用 |
| 旧归档 CSV 三列 `(设备号, 原量, 原单位)`，如 `S1,10,摄氏`，现版中止后重开原一行 | `csv_archive.parse_archive_csv/write_archive_csv`（精确表头、BOM/空白容错、严格校验）；`BatchLedger.reopen_archive_csv/reopen_archive_row` 在中止后的现版下重开，按恢复的旧登记解析为 `S1,10,摄氏 -> 10`，不会套用已中止的半度规则；重复打开同一文件幂等 |

## 核心 API 速览

```python
from measure_batch import (
    BatchLedger, Signer, DeviceDefinition, SourceProvenance,
    MeasurementDocument, ConversionRegistry, write_archive_csv,
)

signer = Signer("authority-secret")
registry = ConversionRegistry()          # 当前 v1：摄氏恒等转换
ledger = BatchLedger(registry=registry, signer=signer)

old_def = DeviceDefinition("DEV-S1", "1", "temperature", "摄氏", 1.0).signed_copy(signer)
ledger.register_definition(old_def, commit_change=False)

new_def = DeviceDefinition("DEV-NEW", "sign1", "new_shape", "半度", 0.5).signed_copy(signer)
_, change = ledger.register_definition(new_def, change_id="CHG-HALF")  # 登记 v2

signed = ledger.submit_document(MeasurementDocument(
    document_id="doc-1", device_id="S2", shape="new_shape",
    value=10, unit="半度",
    source=SourceProvenance.from_definition(new_def),
))
assert signed.finished_value == 5

pending = ledger.submit_document(MeasurementDocument(
    document_id="doc-2", device_id="S3", shape="new_shape", value=10, unit="半度",
))
assert pending.status.value == "pending_review"

change.abort()                          # 中止半度登记，现版回到 v1
rows = ledger.reopen_archive_csv("S1-old-archive.csv")  # S1,10,摄氏 -> 10
```

## 设计要点

- 信任边界在**记录自带且可验证的来源**，而非“系统里存在某个形状的定义”；因此同形无来源条不会被新定义自动认领。
- 原始字段与派生结果分离：`raw_value/raw_unit/report` 永不变更；转换结果与谱系只在准入/重开时快照一次。
- 登记、定义、条目、出件、审计事件均为冻结数据类；台账用 `RLock` 保护，可多线程并行提交。
- 支持 JSON 快照 `save_json/load_json`（含登记版本、变更、定义、条目、出件、事件）。
- 提供 `measurement_batch`、`batch_ledger`、`conversion_registry`、`measurement`、
  `device_measurement`、`gsb1109` 等同实现别名模块。
