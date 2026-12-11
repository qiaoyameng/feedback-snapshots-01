# 可重开出件接续演示（aiosqlite 本地入口）

复现"增量扫表第一页后掉线、停机期间跨连接撤回并更正、重开接续"的完整场景，
所有状态只依赖 SQLite 落库台账，进程重启后仍可重开查询。

## 运行

仓库根目录下，任选一个已安装 aiosqlite 的解释器：

```sh
.venv/bin/python -m resume_demo demo          # 端到端场景 + 内置断言
python3 -m resume_demo demo --db test.db.x    # 指定库路径（默认 test.db.resume）
```

库文件名匹配仓库 `.gitignore` 的 `test.db*`，不会进入版本库。

## 重开查询入口

```sh
python -m resume_demo reports            # 全部发布版/接续版
python -m resume_demo report R1          # 单轮报表（R1 即历史版，含 A=4）
python -m resume_demo watermarks         # 各区后续从哪个事件序号接
python -m resume_demo receipts           # 全部回执台账
python -m resume_demo receipt RC-R1-A-E1 # 按唯一回执号重查一笔
python -m resume_demo history A          # A 的全部历史版本（4 与 7）
python -m resume_demo facts              # 各区当前事实
python -m resume_demo build R2 R3        # 在已有库上再续一轮（验证链式幂等）
```

`--db` 放在子命令前后均可。

## 场景与断言要点

时间线见 `scenario.py`：

1. 首轮 `R1` 只扫到南区第一页 `A=4`，下游已 ACK，南区检查点停在页首
   （`event_seq=0`）后掉线。
2. 停机期间另一连接：`WITHDRAW` 撤回南区 A（撤回回执也被下游 ACK），
   再在北区 `UPSERT` A 并更正为 7；当前南区 6、北区 9。
3. 重开时旧读取视图不可恢复（`readable=False`），仅凭台账重建接续版 `R2`。

断言覆盖：

- 旧轮已取得的南区 A=4 以 `CARRIED` 行保留并复用原回执号，不重复投递。
- B=6、C=2 作为 `FRESH` 补齐；北区 A=7 作为 `CORRECTION` 后到更正。
- 被更正/撤回的沿用行 `active=0`，不计入区合计；合计为南区 6、北区 9。
- 回执唯一且幂等：旧 A 与撤回各只 1 笔，即便撤回已被下游接收，重开也不重复扣 A；
  同一接续轮重开结果与回执数不变。
- 检查点推进到各区最后事件序号；`history A` 同时给出 `qty=4 SUPERSEDED`
  与 `qty=7 PUBLISHED`，`report R1` 仍能查到历史版 A=4。

## 表结构（见 `schema.py`）

- `item_events`：只追加事件流，`event_seq` 为全局递增序号，是扫表与检查点的基准。
- `items`：当前事实，由事件回放维护。
- `snapshot_facts`：已发布事实快照，`carry_status` 标记 `PUBLISHED/SUPERSEDED`。
- `region_watermark`：各区检查点（下次从该序号之后扫）。
- `delivery_receipt`：回执台账，回执号为主键，`PENDING/ACKED`，可按号重查。
- `report_run` / `report_line` / `region_totals`：报表轮次、行（含 `active`）与区合计。
