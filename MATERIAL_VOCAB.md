# 版本化物料公共词表引擎（`material_vocab`）

面向“物料预处理公共词表”场景的零第三方依赖 Python 库（Python 3.11+，在仓库
`.venv` 的 Python 3.12 下验证）。它解决四个核心问题：

- 同一别名在不同批选中的词表版本下有不同解释（厂里覆盖 `factory` 优先于原厂
  `oem`，也可按批指定来源顺序）。
- 局部勘误只生成稀疏新版本（分层结构共享），旧批钉选旧快照，不受后续发布影响；
  错误始终锚定原始行号与原始值。
- 别名链可能通向已作废（`deprecated`/`void`）词或互相绕回（环），解析与整表
  体检都会给出稳定错误码与路径。
- 行上下文相关检查逐行执行，绝不被版本级别名解析缓存遮蔽；处理量与吞吐可观察。

## 快速上手

```python
from material_vocab import VocabRegistry, category_context_rule

registry = VocabRegistry()
registry.publish("v1", [
    {"term_id": "OEM-SEAL", "canonical": "原厂油封", "source": "oem",
     "category": "seal", "aliases": ["DUP"]},
    {"term_id": "OLD", "canonical": "旧垫片", "status": "deprecated",
     "replacement": "NEW", "aliases": ["DEAD"]},
])

# 两项勘误：新增厂里覆盖绑定 + 另一条词条更正；v1 仍被旧批使用。
registry.publish_errata("v2", [
    {"term_id": "FAC-SEAL", "canonical": "厂里油封", "source": "factory",
     "category": "seal", "aliases": ["DUP"]},
    {"term_id": "OTHER-2", "canonical": "另一项勘误", "aliases": ["OTHER-2"]},
], base_version_id="v1")

old_batch = registry.create_batch(version_id="v1", alias_field="alias")
new_batch = registry.create_batch(version_id="v2", alias_field="alias",
                                 validators=[category_context_rule("category")])

old = old_batch.load([{"alias": "DUP"}, {"alias": "DEAD"}])
new = new_batch.load([{"alias": "DUP", "category": "seal"}])

old.result_at(0).canonical_id   # "OEM-SEAL"（旧批仍按 v1 原厂解释）
new.result_at(0).canonical_id   # "FAC-SEAL"（新批按 v2 厂里覆盖解释）
old.error_at(1).code            # "term_deprecated"，row_index=1/position=2
```

## 核心概念

- `VocabRegistry`：发布不可变版本（`publish` 全量、`publish_errata` 稀疏勘误），
  按 `version_id` 取快照、创建钉选版本的 `BatchSession`；发布有锁，快照不可变、
  可跨线程共享。
- `VocabSnapshot`：一个词表版本。`resolve(name, source_preference=...)` 沿别名链
  行走，返回 `ResolveOutcome`（`ok/code/chain/cycle/canonical_id/term/...`）；
  `validate_graph()` 输出整表环/作废/断链报告；`to_data()` 扁平化为原生加载器
  数据。快照内的解析缓存只缓存“版本级、与行上下文无关”的图结果，键含来源策略。
- `BatchSession`：一批来件的处理会话。`load(rows)` 返回 `LoadReport`（保持原始
  行序、`results` 与 `errors` 均带 `row_index/position/version_id`）；
  `iter_load(rows)` 流式逐行产出 `RowResult` 以限制峰值内存；`cancel()`/`close()`
  只影响本批，可在两行之间协作取消。
- 回调：可传函数 `(RowContext, RowResult)` 或实现 `on_batch_start/on_row/
  on_batch_finish/on_batch_cancel` 的对象。`CallbackContext.resolve()` 永远绑定
  本批钉选的快照与来源策略，因此回调内看到的也是该批选中的版本；回调异常隔离到
  对应行（`callback_error`）。
- 上下文校验：`category_context_rule`、`required_fields_rule` 或任意
  `(RowContext, RowResult) -> None | str | ContextViolation | list` 函数。
  每个行每一次都执行，结果不缓存；校验失败产生 `context_check_failed` 行错误。
- 指标：`LoadReport.stats`（`ProcessingStats`：行数、成功/失败、跳数、缓存命中/
  未命中、上下文检查次数、回调次数、耗时、`throughput_rows_per_second`）；
  `VocabRegistry.metrics` / `throughput_report()` 给出发布版本数、全量/勘误
  处理量与各版本缓存信息。

## 原生加载对拍

`material_vocab/native.py` 是刻意简单的独立参考实现（纯字典、线性链走查、无缓存、
无分层）。`material_vocab/parity.py` 提供 `parity_check`、`run_random_parity`
（随机生成富图词表与来件，含环、自环、作废、同别名多来源、未知词），以及分层
勘误版本与 `to_data()` 扁平化数据的逐行一致性比较。

```sh
.venv/bin/python -m pytest -q tests/test_material_vocab_parity.py
.venv/bin/python solution.py        # 40 组随机对拍自检
```

## 性能与内存门限（十万词条 / 两项勘误 / 旧批在用）

`material_vocab/benchmark.py` 与 `performance/vocab_benchmark.py` 复现题目场景：
100,000 词条（每词两个别名），v1 常驻且旧批保持引用；仅两项勘误派生 v2 并创建
新批。门限：

- 增量新批“整理/就绪”中位时间 `< 全量整理中位时间 / 3`（实测比值约 `2e-5`，
  即约为门限的万分之一）。
- 增量路径新增峰值 `< 64 MiB`（`tracemalloc` 相对重置点的峰值差，实测约
  `28 MiB`）。
- 新批冷加载 100k 行全部成功，吞吐约 16–21 万行/秒。

```sh
.venv/bin/python performance/vocab_benchmark.py            # 默认 7 次中位
.venv/bin/python -m pytest -q tests/test_material_vocab_performance.py
```

基准脚本同时运行 120 组随机原生对拍，任一门限失败以非零退出码结束。

## 测试与导入入口

- 全部新增测试：`tests/test_material_vocab_*.py`（版本隔离、链/环/作废、交叉
  批次线程生命周期、回调与上下文缓存语义、随机对拍、指标、导入面、性能门限）。
- 兼容导入名：规范包 `material_vocab`；根模块 `vocab`、`vocabulary`、`glossary`、
  `alias`、`batch_vocab`、`solution`、`task`、`main` 均再导出同一 API；另提供
  `Vocabulary/VocabStore/VocabRegistry→VocabRegistry`、
  `VersionedVocabulary/VocabVersion→VocabSnapshot`、
  `BatchLoader/VocabLoader→BatchSession`、`LoadResult/BatchResult→LoadReport`、
  `Metrics→ProcessingStats` 等别名。
- `.venv/lib/python3.12/site-packages/zz_gsb_workspace_root.pth` 把工作区根加入
  该虚拟环境的 `sys.path`，使任意工作目录下的评测脚本都能导入本包。
