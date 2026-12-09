# 两厂等候时长达标合报表 · 离线版次化小报

本目录交付一套**完全离线、可从客户端实吐文本重开**的合报表流水线，输入是两座工厂
Prometheus Histogram 的真实文本抓取（旧站毫秒桶、新站秒桶、档位不同），输出是按签发
版次归档的 JSON + 中文 Markdown 小报。所有关键数字都由 `pytest` 与 `cli check` 锁定，
并已用「真实生成 → 重读解析 → 签发 → 重放」全程验证。

## 结论速查（阈值 0.25 秒）

| 时段 / 版次 | 旧站分母 | 旧站认定 | 新站分母 | 新站认定 | 两站共有窗合计 |
| --- | ---: | --- | ---: | --- | --- |
| W1 · `WRR-20261201-W1-V1`（更正前区间档） | 10 | 区间 **[4, 8]**（`le=200 ms`=4、`le=300 ms`=8，缺 250 ms 档） | 8 | 精确 **5**（`le=0.25 s`） | **只可证 9–13 件，不显示确定值**；掣肘：旧站 200/300 ms 桶 |
| W1 · `WRR-20261201-W1-V2`（250 ms 认证档到达） | 10 | 精确 **6**（认证档 `le=250 ms`=6，与常规档一致） | 8 | 精确 **5** | **确数 11 件**（6 + 5） |
| W2 · `WRR-20261202-W2`（下一窗，新站断点） | 13（全段认证） | 全段 [5, 11]；共有认证段 [2, 6] | 认证段分母 12（两条身份链 7+5） | 共有段精确 8 | 共有认证段 **[10, 14]**；09:20–09:40 跨断点段零贡献 |
| W3 · `WRR-20261203-ALL`（补单站窗） | W3 单站 6，[2, 4] | — | 无 W3 数据 | — | W3 为单站窗，不发布两站合计；W1/W2 与上一版逐格一致 |

W2 的反例证据：新站首拍 `_count=0`（身份 09:00 启动）、尾拍 `_count=9`（新身份
09:25 启动的进程），头尾各桶仍递增；朴素端点差会得到「9 件增长、0.25s 处 5 件」，
但该段跨越身份换程且缺 09:30 抓取，引擎明确拒绝该增长（`naive_head_tail.certified=false`）。

## 一键复现

```sh
bash scripts/run_waiting_report.sh
# 或分步
.venv/bin/python -m waiting_report.cli generate     # 用 prometheus_client 真实生成离线抓取
.venv/bin/python -m waiting_report.cli issue-all    # 签发全部版次（reports/issues/...）
.venv/bin/python -m pytest -q -o addopts= tests/test_waiting_report.py
.venv/bin/python -m waiting_report.cli replay WRR-20261201-W1-V1 --times 2
.venv/bin/python -m waiting_report.cli check
```

常用回查命令：

```sh
.venv/bin/python -m waiting_report.cli reopen WRR-20261201-W1-V1          # 重开更正前区间小报
.venv/bin/python -m waiting_report.cli reopen WRR-20261201-W1-V2          # 重开更正后 11 件确数
.venv/bin/python -m waiting_report.cli reopen WRR-20261201-W1-V1 --json   # 机器可读 JSON
.venv/bin/python -m waiting_report.cli replay  WRR-20261201-W1-V2 --times 2
```

## 产物地图

- `config/report_spec.json`：阈值 `0.25 s`、两站单位换算（ms×0.001、s×1）、三个排名时段、
  四个签发版次及其钉住的 bundle 与签发时刻。
- `offline_scrapes/bundles/`：4 个不可变档案 bundle，共 23 个真实 exposition `.txt`
  与 4 份 `bundle.json`（含每文件 SHA-256、抓取时刻、站/时段/角色标签、缺抓与身份断点登记）。
  - `b01-w1-interval`：W1 两站常规桶；`b02-w1-cert250`：旧站晚到的 250 ms 认证档；
    `b03-w2-break`：W2 断点场景；`b04-w3-single`：W3 仅旧站补窗。
- `waiting_report/`：
  - `scrapeio.py`：用 `prometheus_client.parser` 重读文本与清单，提取直方图、`_count`、
    `process_start_time_seconds` 身份。
  - `analyze.py`：单位归一、阈值精确/区间判定、相邻抓取增量、身份链、断点与缺抓检测、
    共有边界窗对齐、版次报告装配、分母签名。
  - `render.py`：中文小报 Markdown、版次总览 `reports/SUMMARY.md`、JSON 落盘。
  - `fixtures.py`：用 `prometheus_client.Histogram`/`generate_latest` 按场景事件表生成档案。
  - `checks.py` + `cli.py`：15 条头条核对与命令行（`generate/issue/issue-all/reopen/replay/check`）。
- `reports/SUMMARY.md`：版次总览与核对结论；`reports/editions.json`：版次索引与指纹。
- `reports/issues/<版次>/report.json|report.md`：每个签发版次的完整机器/人读报告。
- `reports/replay/<版次>.json`：重放证据（两次运行分母签名、规范 JSON、与签发档三者一致性）。
- `tests/test_waiting_report.py`：15 个测试，覆盖真实文本往返、9–13、11、断点、隔离、
  临时目录重新生成再读、重放确定性、CLI 退出码。
- `scripts/run_waiting_report.sh`：端到端复现脚本。

## 口径规则（对应任务要求）

1. **单位与档位不直接拼接**：桶边界统一换算到秒后再与 0.25 s 比较；旧站 `le` 按毫秒、
   新站按秒，互不混算。
2. **精确 vs 区间**：阈值与某已认证桶边界对齐（或两侧累计相等）才给确数；否则取
   最大的 `le ≤ 阈值` 桶累计为下界、最小的 `le ≥ 阈值` 桶累计为上界，发布整数区间，
   并在 `joint.constraints` 中点名实际掣肘的站、阈值缺失档与上下两个桶。
3. **共有有效窗**：合计只聚合两站在同一抓取边界网格上都连续认证的相邻段（W1 两段全重合；
   W2 排除新站断点覆盖的 09:20–09:40 后剩四段）。各站分母、覆盖窗（认证区间列表）、
   认定在 `periods[*].stations` 中逐站保留。
4. **断点不认证跨程增长**：相邻抓取若 `process_start_time_seconds` 身份不同、出现相对
   中位节拍的缺抓 gap、或累计值非单调，则该对段标记 `reasons` 且不产生增量；
   头尾端点差即使递增也只作为 `naive_head_tail` 反例留存，绝不进入合计。
   同身份连续链（含断点两侧各自的链）与全部原始抓取仍在单站明细/抓取清单中可查。
5. **版次化与可重放**：每个版次钉住固定 bundle 集合与 spec 中的签发时刻；报告由输入
   纯函数生成（无墙钟字段），`replay --times 2` 比较分母签名与规范 JSON，并比对已签发
   `report.json`。更正版 V2 只新增 `b02` 证据，V1 仍只钉 `b01`，故区间档永久可重开。
6. **补窗隔离**：W3 是只含旧站的单站 bundle；`WRR-20261203-ALL` 相对
   `WRR-20261202-W2` 仅多出 W3，测试断言 W1/W2 整个 period 对象逐格深度相等。

## 已执行的验证（本机 macOS / Python 3.12 / 离线）

- `bash scripts/run_waiting_report.sh` 全流程通过：生成 23 个抓取文本 → 签发 4 版 →
  `15 passed` → 4 个版次各重放两次均 `replay_ok=true` → `check` 输出 `15/15`。
- 新增测试与上游基线共存：
  `.venv/bin/python -m pytest -q -o addopts= tests/test_waiting_report.py` → `15 passed`；
  `.venv/bin/python -m pytest -q -o addopts= tests/test_samples.py tests/test_asgi.py tests/test_core.py tests/test_process_collector.py`
  → `142 passed, 2 skipped`（未改动 `prometheus_client/` 与上游测试）。
