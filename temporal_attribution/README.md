# 双时态证据归属（temporal_attribution）

按“真实业务发生 + 当时所知资料”计算号码与具名组之间归属的独立组件，不依赖
marshmallow 本体，仅使用 Python 标准库。

## 业务规则

- **甲件** `RelationReport`：只有关系号与测量时刻，界定被观测的业务时段，
  本身不能产生任何具名组归属。
- **乙件** `GroupWarrant`：具名组 + 有效期 + 签发时刻，是唯一的批准文件；
  带 `corrects_doc_id` 的乙件是局部更正。
- **局部更正只裁剪自身有效期**：被更正件在更正窗口之外原样保留，旧时段不被
  覆盖；更正先于被更正件到达时挂起，目标件到达后自动受理（与到达顺序无关）。
- **冲突冻结**：同一业务时刻存在两个及以上不同具名组的同权证据时，仅在真实
  重叠的业务区间标记 `FROZEN_DISPUTE`；同组多份证据不算冲突。
- **无授权不生成关系**：没有任何乙件覆盖的观测时段标记 `UNSUPPORTED`，
  系统不会拼出没有批准文件支持的“顺滑长关系”。
- **双时态查询**：`Publisher.view_as_of(relation, as_of)` 只使用该知会时刻
  之前签发的资料复现历史视图；每次 `publish` 产出不可变 `Version`，旧版本
  整体保留，可与新版本并存查询、逐段复核。

## 结构

- `model.py`：两类来件、`Authorization`、`Segment`、`Version` 等领域模型。
- `ledger.py`：列存追加式台账，负责幂等去重、授权来源核验、悬空/挂起更正、
  确定性事件日志与脏关系跟踪。
- `engine.py`：授权派生（更正裁剪）、扫描线分段、冲突冻结与 as-of 复现。
- `publisher.py`：增量发布。未变化关系通过 `LayeredRelations` 分层映射共享
  段元组引用，发布不复制整卷字典。
- `reload.py`：携带授权清单的确定性重载与规范化指纹 `canonical_version`。

## 验收

```sh
.venv/bin/python -m pytest -q tests_attribution/
# 调整规模（默认 1,000,000 份来件）
ATTR_PERF_SCALE=100000 .venv/bin/python -m pytest -q tests_attribution/test_performance.py
```

百万来件实测（20 万关系）：全量发布约 2.15 s，单关系改签的增量重发布
约 0.14 ms（远低于整卷的四分之一），增量分配峰值约 0.003 MiB（上限 64 MiB），
新旧两版本可并存查询。
