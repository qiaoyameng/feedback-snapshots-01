# 设备台合并：四组合决议与可复跑入口

本目录是本地可执行的 SQLite 工具。所有结论都从 `device_merge/schema.sql` +
`device_merge/seed.sql` 的初始数据计算，并由 `verify` 实际读回核对；没有依赖
外部服务或网络。运行环境为仓库自带 Python 3.10+，只需标准库。

## 四组合决议

| 组合 | 初始状态 | 结论 | 可执行性 |
| --- | --- | --- | --- |
| A | 有签单 `SIGN-A-2026-001`，确认 `A-1001` 与 `A-1001-old` 同一设备；两份验收 `ACC-A-001`/`ACC-A-OLD-002` 同时段冲突 | `blocked_pending_decision`，两份记录原样保留、各可查 | 未另行批准保留决定前拒绝受理；批准后可 `ready_with_retain`，整组才可继续 |
| B | 有签单 `SIGN-B-2026-002`；维修、检验、验收时段均不冲突 | `ready` | 批准后一次事务完成，7 条真实引用全部回到 `B-2001` |
| CP-NAME | `C-3001` 只在两个厂显示相同，没有签单 | `independent_no_merge` | 永不合并，两台设备保持独立 |
| ONE-SIDED | 映射只有旧系统一侧编号，目标编号为空 | `pending_manual_check` | 不推断、不合并，留待核对 |

A 整组待核：`status=blocked_pending_decision` 时 `can_apply=false`，维修引用也
不先转；两份验收仍分别挂在原位、都可查。预检命中固定输出两条业务引用：
`ACC-A-001` 与 `ACC-A-OLD-002`。带 `--retain-acceptance-ref` 时仍输出这两条，只是 `retain_decision` 指明保留哪条；
未给决定时 `can_apply=false`，给决定后 `status=ready_with_retain`。保留决定不得
由同一批文本隐含推断，必须在 `request` 时带独立 `--approval-ref`。

## 初始预检

以下命令均从仓库根目录执行。

```sh
python3 -m device_merge init --db var/device_merge.sqlite --force
python3 -m device_merge preflight --db var/device_merge.sqlite \
  --out var/01-preflight.json
```

结果中 `summary.ready == ["B"]`；A 的 `acceptance_conflicts[0].business_refs`
为 `["ACC-A-001", "ACC-A-OLD-002"]`；CP-NAME 和 ONE-SIDED 分别落在
`independent_no_merge` / `pending_manual_check`。`preflight` 以只读方式打开数据库。

## B：批准、受理、实际归并

```sh
python3 -m device_merge request --db var/device_merge.sqlite \
  --group B --approval-ref APPROVAL-B-2026-001 --approved-by 王主管
# 打印 request_id，然后：
python3 -m device_merge apply --db var/device_merge.sqlite \
  --request-id REQ-B-<hash>
python3 -m device_merge verify --db var/device_merge.sqlite
```

`request` 先在自己的事务里落 `merge_request.status='accepted'`。`apply` 在
`BEGIN IMMEDIATE` 中完成：把旧设备所有真实引用改挂到主设备、为每条引用写入
`reference_history` 的关闭/新开版本、把旧设备标记为 `merged`，最后才 `COMMIT`。
任一步失败或进程在提交前断开，整笔回滚，读者只看到完整旧关系；请求仍为
`accepted`，用同一 `request_id` 重试成功后才看到完整新关系。

## 短暂读者、失败与恢复（一条命令复跑）

```sh
python3 -m device_merge demo --workdir var/demo
```

`demo` 会产生 `var/demo/out/` 下的 JSON 证据并断言：

- `05-live-transient-reader.json`：`apply` 已执行写语句但尚未 `COMMIT`，用
  `--continue-file` 暂停时，独立 `live` 进程读到的 B 关系与初始完全一致。
- `10-live-after-disconnect.json`：模拟进程在提交前死亡，B 仍为完整旧关系，
  请求仍为 `accepted`，旧 `history --as-of` 查询仍可执行。
- 同一 `request_id` 重试 `request` 返回 `created=false`，`apply` 成功后 B 的
  7 条引用全部在 `B-2001`，`verify` 通过，历史查询可再次复跑。
- `03-history-initial.json` 与 `15-history-rerun.json` 内容一致：`history`
  只输出 `as_of` 当时已成立的事实，不泄漏后来的关闭时间或设备状态。源数据
  完全固定，因此从头重跑 `demo` 的输出也逐字节稳定（测试里用完整 JSON 相等
  断言，demo 里对同一数据库的两次查询做相等断言）。

## A：未决原样保留，批准后保留其一

未批准时：

```sh
python3 -m device_merge request --db var/device_merge.sqlite \
  --group A --approval-ref APPROVAL-A-UNDECIDED --approved-by 赵主管
# 退出码 2；预检仍列出 ACC-A-001 / ACC-A-OLD-002，数据不变
```

另行批准保留其一后（示例保留 `ACC-A-001`）：

```sh
python3 -m device_merge preflight --db var/device_merge.sqlite \
  --group A --retain-acceptance-ref ACC-A-001
python3 -m device_merge request --db var/device_merge.sqlite \
  --group A --approval-ref APPROVAL-A-RETAIN-2026-001 --approved-by 赵主管 \
  --retain-acceptance-ref ACC-A-001
python3 -m device_merge apply --db var/device_merge.sqlite \
  --request-id REQ-A-<hash>
```

两条验收都改挂到 `A-1001`，但被弃的一条只改为
`status='superseded'`、`superseded_by`、`superseded_at`，不删除；`live` 和
`ref-history` 都能查到。两种情形下列出的命中引用都仍是那两条。

## 旧报表与引用历史

```sh
# 归并前/后都用同一 as-of 复跑，结果不变，且能找到原始编号
python3 -m device_merge history --db var/device_merge.sqlite \
  --as-of 2026-12-01T00:00:00Z --group B

# 单条引用的完整版本链
python3 -m device_merge ref-history --db var/device_merge.sqlite \
  --business-ref WO-B-OLD-88

# 归并后按生效时间查看新编号
python3 -m device_merge history --db var/device_merge.sqlite \
  --as-of 2026-12-12T10:00:00Z --group B
```

`reference_history` 以 `valid_from <= as_of < valid_to` 为唯一版本语义，初始
开放版本在归并时关闭并新开一条，旧报表始终按业务引用回查原始
`device_no_snapshot`。

## 本地契约测试

```sh
python3 -m unittest tests.test_device_merge -v
```

7 个用例覆盖：初始四组合、A 缺决定拒绝且数据不动、A 批准保留后 supersede、
B 全量引用归并、历史复跑稳定、提交前断开后旧查询与恢复、以及保留决定仍报告
两条命中引用。测试使用 `tempfile` 建库，不触碰 `var/` 以外的状态。
