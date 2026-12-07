# 站点事实库：日常入仓 + 补历史维度后重算（sqlite-utils）

本目录在本机 `sqlite-utils`（仓库内可编辑安装的 4.2.2，即“本机版本”）之上，
实现了站点事实库的维度归属收口。两条业务工作流共用同一个维度查询入口，
并完整复现题面的 `e1=10:00 / e2=10:30` 时间线与全部核验点。

## 运行方式

使用 `.feedback/requirements.txt` 锁定的本机虚拟环境（仓库根目录）：

```sh
# 端到端情景核验（47 项断言，全部通过退出码 0；默认重建 ./site_facts_demo.db）
.venv/bin/python -m site_facts.scenario

# 收拢前后短例对照（无更正，站点 + 半开时段）
.venv/bin/python examples/compare_consolidation.py

# 行为测试
.venv/bin/python -m pytest -q -o addopts= tests/test_site_facts.py

# 基线原子事务测试（环境自检）
.venv/bin/python -m pytest -q -o addopts= tests/test_atomic.py
```

情景脚本也支持 `--db /path/to.db` 指定库文件、`--keep-db` 保留已有库。
生成的 `site_facts_demo.db` 已被 `.gitignore` 的 `*.db` 规则忽略，可用
`.venv/bin/sqlite-utils tables site_facts_demo.db` 直接查看。

## 代码布局

- `site_facts/dimensions.py` —— **收拢后的唯一维度查询入口** `resolve_dimension(db, site, event_time)`，
  规范 SQL 常量 `DIMENSION_MATCH_SQL`。半开谓词
  `valid_from <= t AND (valid_to IS NULL OR t < valid_to)`；多段重叠时
  `ORDER BY rev DESC, rowid DESC LIMIT 1`（同段更正取最新证据）。
- `site_facts/store.py` —— 基于 `sqlite_utils.Database` 的建库与表结构
  （`dim_segment` / `fact` / `report` / `report_attribution` / `attribution`）。
- `site_facts/workflows.py` —— 两条工作流与报表冻结：
  - `ingest_event()`：日常逐行入仓，返回回单
    `{fact_id, site, event_time, status, pending, dim_id, object_name, rev}`；
  - `recompute_site()` / `recompute_all()`：夜间按站点批处理重算，
    每条事实仍调用 `resolve_dimension`，对 `attribution` 按 `fact_id` 幂等 upsert；
  - `issue_report()`：签发报表并把当前匹配归属冻结进 `report_attribution`
    （`ON CONFLICT DO NOTHING`，快照永不覆盖），并给事实盖首次冻结版次；
  - `night_review()`：先重算，再把首报书冻结归属与当前事实归属逐项对照。
- `site_facts/scenario.py` —— 题面时间线的可执行核验（`run_scenario()` / `main()`）。
- `examples/compare_consolidation.py` —— 收拢前两份内联重复查询（逐行副本 A、
  站点批副本 B）与收拢后统一入口的短例对照，含 10:00 / 12:00 半开边界。
- `tests/test_site_facts.py` —— 10 个测试锁定边界语义、收拢等价、回单三要素、
  冻结不可变、幂等计数、下一区间修订隔离与两个脚本的可运行性。

## 数据模型与关键语义

- `dim_segment` 是**只追加**的维度证据段：`dim_id` 为稳定标识，
  `[valid_from, valid_to)` 为半开生效段（起点含、终点不含，`valid_to NULL` 开放），
  `rev` 为证据版次。维度更正（修订单）以更高 `rev` 的新行追加到**同一生效段**，
  不删除、不改写旧行。
- `fact` 携带 `site`、`event_time` 与 `frozen_report_version`
  （该事实首次被冻结进的报表版次：`e1 → R1`，`e2 → R2`）。
- `report_attribution` 是报表冻结书：`(report_version, fact_id)` 主键，
  永久指向签发时采用的 `dim_id` 并冗余冻结对象名。因此维度更正后，
  已签发报表（R1）仍读原维度 `dim-s01-old-segment-1000-1030`；
  当前视图经统一入口转到更正段 `dim-s01-renamed-amendment-1000`。
- `attribution` 是当前归属工作表，每个事实一行（待补时 `status='pending'`、
  `dim_id NULL`），重算走 upsert，重复执行行数恒等于事实数。

## 题面情景的预期核验结果

| 阶段 | 事实 | 结果 |
| --- | --- | --- |
| 白天入仓 e1=10:00（仅有旧名段 `[10:00,10:30)`） | e1 | 回单采用 `dim-s01-old-segment-1000-1030`（一号仓·旧名），`pending=False` |
| 签发首报 R1 | e1 | R1 冻结 e1 → 旧维度；e1.`frozen_report_version=R1` |
| 首报后入仓 e2=10:30 | e2 | 整点为旧段半开终点（不含），无匹配段 → 回单 `pending=True` |
| 半夜补修订单 + 10:30 新维度 | — | 追加 `dim-s01-renamed-amendment-1000`（同段 `[10:00,10:30)`，rev=2，新名）与 `dim-s01-dimension-from-1030`（`[10:30,11:00)`） |
| 夜间复核（首报书 vs 现行） | e1 | R1 仍为旧维度/旧名；现行转到更正段/新名，`changed=True` |
| 夜间复核 | e2 | R1 未收录 e2；现行由 10:30 段补齐为 `dim-s01-dimension-from-1030` |
| 签发夜间复核版 R2 | e1/e2 | R2 冻结 e1→更正段、e2→10:30 段；R1 快照保持 1 行不变 |
| 相同资料重复重算两次 | — | `attribution` 恒为 2 行，逐项归属签名不变；冻结行恒为 3 |
| 追加仅影响下一区间的修订 `[11:00,12:00)`（rev=3） | 探测 11:30 | 命中 `dim-s01-next-interval-revision-1100-1200` |
| 修订后重算 | e1/e2 | e1 仍→更正段、e2 仍→10:30 段；归属行仍为 2；R1/R2 冻结均不变 |

最终计数：维度段 4 行、当前归属 2 行、报表冻结快照 3 行（R1×1 + R2×2），
情景脚本 47/47 项核验通过。
