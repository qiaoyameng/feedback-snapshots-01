# 班次 Gauge 对账与版本化报告（`gauge_shift`）

面向“不同库区 Gauge 采样频率差异大、调度日报直接平均抓取行、停采被当零、
两路同源数据有时相同有时矛盾”的场景，提供一套**按时长归属、按证据定级、
按版本留存**的班次对账能力。纯 Python 标准库实现，Python ≥ 3.10，无第三方依赖。

## 要解决的失真

- **行数平均被密采站放大**：一个值的真实有效时长是 10 分钟，与它被抓了
  1 行还是 50 行无关。直接 `sum(行值)/行数` 让采样密的库区在峰值平台上
  占更多权重。
- **停采被当成零**：明确停采是“这段时间没有观测”，不是“积压为 0”。
  把停采补零或纳入分母，会把均值从 `13又1/3` 错算成 `3又1/3`。
- **多源矛盾被 silently 平均**：两路覆盖同一设备时，同值应合并为一条
  确认（不重复计权）；相冲的时间片必须浮出为“并列待核”，并保留两路证据。
- **跨班归属错误**：一条签认值的有效时段跨过班次边界时，必须在边界处
  切开，上下两段分别计入真实所属班次。
- **报告不可回溯**：每一版透视（pivot）与明细（detail）都要真实落盘、
  可在新进程独立重开；新确认只改对应覆盖窗，旧版永远对得回自己的依据。

## 核心口径（与题目算例一一对应）

时间轴用所有证据端点和班次边界切成**原子时间片**，每片按整数秒计权，
数值用 `fractions.Fraction` 精算：

```
确认平均 = Σ(确认片取值 × 片长秒数) / Σ(确认片秒数)
可证工时 = Σ(确认片秒数) / 3600
```

题目基准算例（`gauge_shift/demo.py::canonical_bundle`）：

- 08:00–08:10 签认值 `10`（有效十分钟）；
- 08:10–08:15 签认值 `20`（有效五分钟）；
- 08:15 起明确停采（不进这 15 分钟统计）。

```
确认十五分钟平均 = (10×10 + 20×5) / 15 = 200/15 = 40/3 = 13又1/3
确认覆盖 = 15 分钟；可证工时 = 0.25 小时；停采区间 = 08:15–09:00（45 分钟）
```

三种多源情形：

1. **第二路同值只给前十分钟增加样本**（`duplicate_source_bundle`）：
   原子片 `08:00–08:10` 上两路值都是 10，合并为一条确认，时长只计一次；
   统计与单源完全相同（仍为 `40/3`、15 分钟），但片段与班次透视的
   `observed_sources` 保留 `src-a, src-b` 两个实际观测源。
2. **其中两分钟另一路给相冲值**（`conflict_bundle`，B 路
   `08:03–08:05` 值 12）：该 2 分钟片归类 `pending_conflict`，
   `PendingInterval` 上并列两条 `EvidenceItem`
   （`src-a=10[r-10min-10]`、`src-b=12[r-b-conflict-2min]`），
   可按班次/设备/时间直接查到；冲突片不进确认统计，
   此时确认平均为 `(8×10 + 5×20)/13 = 180/13`。
3. **新收到签认裁决**（`resolved_bundle`，确认 `08:03–08:05` 采用 10）：
   保存为**下一版**；只有该覆盖窗由待核变确认（`resolved_by` 记录裁决
    id，原始两路证据仍留在明细里），其余时间片的归类与取值逐片不变；
   新版回到 `40/3`、待核 0 分钟。旧版 v0001 重开仍是 `180/13` 与
   两分钟并列待核，且版本目录文件哈希不变。

跨班算例（`cross_shift_bundle`）：值 10 的签认时段 `07:50–08:10`
跨过 08:00 班界，引擎先裁剪到各班次再切分——夜班得 `07:50–08:00`
十分钟（合计 `10×600` 值·秒），白班得 `08:00–08:10` 十分钟，与
`08:10–08:20` 的值 20 合计，白班平均 `(10×10+20×10)/20 = 15`。
两段明细用同一个 `parent_reading_ids` 指回同一条跨班签认。

频率偏差对照（`frequency_bias_bundle` / `frequency_bias_rows`）：
密采站 30 行（20 行值 10、10 行峰值 100），疏采站 2 行值 20。
旧的全量行平均 `1240/32 = 155/4 = 38.75`，被密采高值站主导；
按时长加权的跨站班平均为 `30`（密采站自身时长平均 40、疏采站 20，
等时长跨站合成）。

## 时间片归类规则

| 片上证据 | 归类 | 是否进入确认统计 | 报告去向 |
| --- | --- | --- | --- |
| 仅一路签认值 | `confirmed` 已确认 | 是 | 透视统计 + 明细 |
| 多路签认值相同 | `confirmed`（来源全部保留，时长计一次） | 是 | 透视统计 + 明细 |
| 确认裁决窗给出唯一值 | `confirmed`（带 `resolved_by`） | 是 | 明细保留原始并列证据 |
| 多路值不同 / 值与停采冲突 / 确认互相矛盾 | `pending_conflict` 待核 | 否 | 待核区间 + 两路并列证据 |
| 仅有明确停采 | `stopped` 明确停采 | 否（绝不当 0） | 停采区间 |
| 无任何证据 | `uncovered` 无覆盖 | 否 | 无覆盖区间 |

相邻同类原子片会合并为一个 `PendingInterval`（冲突/停采/无覆盖各一组），
区间带 `segment_ids`、合并去重后的 `evidence` 与冲突 `values`。

## 版本化存储

`ReportStore(root)` 的每个版本是一个**只写一次**的目录：

```
<root>/index.json
<root>/versions/v0001/
  manifest.json        # 版本号、时间、父版本、输入/统计指纹、各文件 SHA-256、班次级摘要
  inputs.json          # 该版完整 InputBundle 快照（旧版自己的依据）
  stats.json           # 班次级精确统计（分数为 "40/3" 字符串）
  pivot.json           # 班次透视 shifts[] + 班次×设备透视 device_rows[]（含待核证据）
  pivot_shift.csv      # 班次透视表
  pivot_device.csv     # 班次×设备透视表
  detail.jsonl         # 原子片段明细，每行一段，含完整 evidence
  detail.csv           # 明细 CSV（证据序列化为 evidence_json）
```

- `store.save(bundle, result)` 永远新建 `vNNNN`，不修改旧目录；
  `index.json` 原子替换并记录父子血缘。
- `ReportStore(root).open("v0001")` 从磁盘重建 `ReportVersion`，
  不依赖任何内存状态，可在新进程中独立重开。
- `ReportVersion.verify()` 做三层对证：文件 SHA-256 与清单一致；
  用 `inputs.json` 重跑引擎的统计指纹等于 `manifest.stats_fingerprint`；
  `detail.jsonl` 按班次汇总的各状态秒数与透视行分钟数一致。
- 新确认的工作流：把新 `Confirmation` 加入输入束 → `reconcile` →
  `store.save(..., parent_version_id=旧版)`；只影响对应覆盖窗，旧版
  仍可 `open` + `verify` 对回自己的统计。

## 库用法

```python
from datetime import datetime
from gauge_shift import InputBundle, Shift, Reading, ReportStore, reconcile

bundle = InputBundle(
    shifts=[Shift("day-20261210", datetime(2026, 12, 10, 8), datetime(2026, 12, 10, 9), "白班")],
    readings=[
        Reading("r1", "GZ-01", "src-a", 10,
                datetime(2026, 12, 10, 8, 0), datetime(2026, 12, 10, 8, 10)),
        Reading("r2", "GZ-01", "src-a", 20,
                datetime(2026, 12, 10, 8, 10), datetime(2026, 12, 10, 8, 15)),
    ],
)
result = reconcile(bundle)
print(result.shifts[0].confirmed_average)   # Fraction(40, 3)

saved = ReportStore("./gauge_report_store").save(bundle, result)
version = ReportStore("./gauge_report_store").open(saved.version_id)
assert version.verify().ok
for item in version.pending_conflicts():
    print(item.start, item.end, [e.to_dict() for e in item.evidence])
```

输入也可以是 JSON（schema 见 `examples/shift_inputs.json`），时间用
ISO 字符串或 `HH:MM`，数值支持整数、小数与 `"40/3"` 分数字符串。

## 命令行

```sh
.venv/bin/python -m gauge_shift demo \
  --store gauge_report_demo_store          # 端到端叙事自检并落 v0001/v0002

.venv/bin/python -m gauge_shift build \
  --input examples/shift_inputs.json \
  --store gauge_report_store               # 对账并保存新版本

.venv/bin/python -m gauge_shift list --store gauge_report_store
.venv/bin/python -m gauge_shift show --store gauge_report_store \
  --version v0001 --detail                 # 重开透视 + 待核并列证据 + 明细
.venv/bin/python -m gauge_shift verify --store gauge_report_store --version v0001
```

也可直接运行脚本：`.venv/bin/python examples/shift_report_demo.py`。

## 测试

```sh
.venv/bin/python -m pytest -q -o addopts= tests/test_gauge_shift.py
```

`tests/test_gauge_shift.py` 共 17 个用例，覆盖：`13又1/3` 精确锚点、
重复源不变、两分钟冲突并列待核、停采非零与补零错误对照、密采行平均
偏差、跨班归属与铺满性、无证据设备记 `uncovered`、版本落盘/重开/
哈希不变/仅目标窗变化、确认采信另一路、JSON 往返、CLI 四子命令、
`python -m` 子进程重开校验、非法区间拒绝等。

上游 prometheus_client 基线测试不受影响（本功能为新增顶层包
`gauge_shift/` 与新增测试文件，未改动 `prometheus_client/`）：

```sh
.venv/bin/python -m pytest -q -o addopts= \
  tests/test_samples.py tests/test_asgi.py tests/test_core.py tests/test_process_collector.py
```

## 模块地图

- `gauge_shift/timeutil.py`：时间解析、整数秒权重、`Fraction` 精确数值与中文带分数。
- `gauge_shift/model.py`：`Source/Reading/StopInterval/Confirmation/Shift`、
  `Segment/EvidenceItem/PendingInterval`、班次/设备报告与 `InputBundle`。
- `gauge_shift/reconcile.py`：端点切分、多源定级、跨班裁剪、合并区间与统计。
- `gauge_shift/legacy.py`：旧的抓取行算术平均（仅作偏差对照，不用于报告）。
- `gauge_shift/store.py`：版本目录写入、CSV/JSONL 透视明细、索引与便捷函数。
- `gauge_shift/report.py`：磁盘重开视图 `ReportVersion` 与三层 `verify`。
- `gauge_shift/demo.py`：题目全部叙事场景的可执行规格与自检。
- `gauge_shift/cli.py` / `__main__.py`：命令行入口。
