# 地区调查看板：覆盖、加权分位与签发版

`datasette.survey` 是内建于本仓库的地区调查发布子系统（Datasette 插件
`datasette.survey.plugin`，已注册为默认插件）。它把“调查框 + 正式权重 +
签票 + 归档/补报”建模为**只追加输入**和**不可变签发版（release）**，按地区发布：

- 人数覆盖（headcount coverage）；
- 权重覆盖（weight coverage）；
- 已确认观测的**最近秩加权分位** P50 / P95（观测合法范围闭区间 `[0, 100]`）；
- 缺报权重导致的分位结果区间；
- 同一受访者并列票的单一相容归属，以及跨地区冲突的解释与“不定分位”；
- 签发版之间的地区更正迁移与旧报表可审计性；
- 分页、区域汇总、JSON 与 CSV 导出对同一 `release_id` 的严格绑定。

## 快速验证

在仓库根目录、使用 `.feedback/requirements.txt` 安装的 `.venv`：

```sh
# 1) 52 项契约/HTTP 自检（内存构造规范场景，含真实 ASGI 路由探测）
.venv/bin/python scripts/survey_demo.py verify

# 2)  pytest 套件（34 项，含 HTTP 插件与文件库自动发现）
.venv/bin/python -m pytest -q tests/test_survey_report.py

# 3)  复现 .feedback 基线（权限资源系统，必须保持通过）
.venv/bin/python -m pytest -q -o addopts= \
    tests/test_allowed_resources.py tests/test_actions_sql.py --asyncio-mode=auto

# 4)  生成含全部边界情形的演示库并起真实看板
.venv/bin/python scripts/survey_demo.py init demos/survey/survey.db
.venv/bin/datasette serve demos/survey/survey.db
# 浏览器打开 http://127.0.0.1:8000/-/survey
```

本环境的沙箱禁止绑定 TCP 端口，因此第 4 步的联网探测在本会话内改用
`httpx` ASGI 传输完成（`tests/test_survey_report.py::test_http_auto_discovers_file_database_like_datasette_serve`
以 `Datasette(files=[...])` 复现 `datasette serve <db>` 的装配路径）；
在正常评审环境中第 4 步可直接运行，路由与模板完全相同。

## 口径定义

设某签发版下地区 `R` 的有效调查框成员为 `F_R`（含未交表者；地区更正会改变
有效归属），每人有正式权重 `w_i`（来自归档给出的调查框与正式权重）。

- 人数覆盖 = `|C_R| / |F_R|`，其中 `C_R` 是本版按“一人一个相容
  `(地区, 值)`”采用的已确认受访者。
- 权重覆盖 = `Σ_{i∈C_R} w_i / Σ_{i∈F_R} w_i`。权重为 `0` 的框成员若交表，
  仍计入人数覆盖与实收，但对加权分位质量无贡献。
- 加权最近秩分位：把已确认观测按值升序，权重块累计 `cum`，目标秩
  `q · Σ w`；第一个使 `cum ≥ q·Σw` 的观测值即分位（不插值，结果必为某个
  已确认观测值）。P50 取 `q=0.5`，P95 取 `q=0.95`。
- 真实值恰好为 `0` 的签票是合法观测，排在秩首并参与累计，不会被
  `value > 0` 之类的过滤抹去。
- 缺报者（框内无任何合法签票）没有确定值：把其权重分别置于合法下限 `0`
  与上限 `100`，得到该地区 P50/P95 的结果区间。缺报权重越大，区间越宽；
  系统不虚构缺报值。

## 身份核对、更正与冲突

每次签发对**全批**按人解析，规则确定且可复现：

1. 观测值必须是 `[0, 100]` 内的有限数；越界签票记为 `rejected` 并附原因，
   不参与采用。
2. 同一人多张合法签票若给出完全相同的 `(region, value)`（两次归档重复、
   并列票），折叠为一条采用记录，快照中每人每版恰好一行。
3. 带 `is_correction=True` 的补报是显式更正：采用**最后一张更正票**的
   `(地区, 值)`；旧地区在新签发版的分母中退下，新地区仅计一次。旧签发版
   的冻结快照仍保留当时归属与分位。
4. 没有更正票时，若普通签票存在两个或更多不相容 `(region, value)`
   （例如同一人在 `east` 交 44、在 `west` 交 55），该人标记为 `conflict`：
   不产生采用值/归属；所有出现相冲签票的地区，其 `quantile_status` 为
   `conflict`、`p50/p95` 为 `null`，并在每个端的报告与看板上附一份逐票
   列出真实签票（票号、批次、地区、值）的中文解释。干净地区仍正常发布。

规范场景 `datasette/survey/demo.py` 把上述每一种情形固化为 v1（两次归档）、
v2（地区更正）、v3（跨区冲突）三个签发版，`scripts/survey_demo.py verify`
对全部手工预期数字做断言。

## 数据模型与 Python API

存储为 SQLite（`datasette/survey/store.py`，单连接 + 锁；支持文件与
`:memory:`）。输入表：

- `survey_batches`：归档/补报批次（`kind='archive'|'supplement'`，全局
  `seq` 决定先后）；
- `survey_frame(batch_id, person_id, region_id, weight, ordinal)`：每批
  自带的调查框与正式权重（两次归档各写一份）；
- `survey_ballots(ballot_id, batch_id, person_id, region_id, value,
  is_correction, ordinal, note)`：签票。

签发即冻结，只追加：

- `survey_releases`：`release_id`、期别、每版递增 `version_no`、标签、
  指纹、幂等键与完整 `summary_json`；
- `survey_release_persons`：该版每人一行的快照（归属、状态、值、权重、
  采纳票、冲突键、证据明细），分页与导出直接读它；
- `survey_release_conflicts`：每版冲突组与各端解释、证据 JSON。

推荐入口 `datasette.survey.SurveyService`：

```python
from datasette.survey import SurveyService, build_demo_service

service = build_demo_service()                 # 内存规范场景，含 v1/v2/v3
service = SurveyService.at_path("survey.db")   # 或自己装配

service.add_archive("arc-1", seq=1, period_id="2026-12",
                    label="第一次归档", frame=[...], ballots=[...],
                    region_labels={"north": "华北", ...})
service.add_supplement("sup-move", seq=3,
                       ballots=[{"ballot_id": "b-fix", "person_id": "p_move",
                                 "region_id": "east", "value": 35,
                                 "is_correction": True}])

release = service.issue_release(release_id="v2", label="补报更正版")
report = service.region_report("v2", "south")      # 该版某地区完整报告
page = service.observations_page("v1", "north", page=1, page_size=5)
summary_csv = service.export_summary_csv("v3")
rows_csv = service.export_observations_csv("v1", "south")
```

`release` 参数接受具体 `release_id`、`vN`/数字版本或 `latest`（每次请求
解析一次具体 id 并在响应中回显）。核心纯函数
`resolve_batch` / `build_release_computation` / `weighted_nearest_rank`
不依赖 SQLite 或 Datasette，可被外部探针直接调用。

## HTTP 入口（插件自动加载）

| 路径 | 说明 |
|---|---|
| `GET /-/survey` | 看板 HTML：版本列表 + 最新版区域汇总 |
| `GET /-/survey.json` | 版本列表 + 最新版完整报告 |
| `GET /-/survey/releases.json` | 签发版列表 |
| `GET /-/survey/releases/<rid>` | 签发版 HTML：区域汇总、迁移与冲突解释 |
| `GET /-/survey/releases/<rid>.json` | 冻结的完整签发报告 |
| `GET /-/survey/releases/<rid>/regions.json` | 该版全部地区报告 |
| `GET /-/survey/releases/<rid>/report.csv` | 区域汇总 CSV（覆盖、分位、区间、状态） |
| `GET /-/survey/releases/<rid>/observations.csv` | 该版全部快照人员 CSV |
| `GET /-/survey/releases/<rid>/regions/<region>` | 地区详情 HTML（指标卡、区间、冲突、分布图、分页表） |
| `GET /-/survey/releases/<rid>/regions/<region>.json` | 地区报告 + 第一页明细分页 |
| `GET /-/survey/releases/<rid>/regions/<region>/observations.json` | 明细分页（`page`、`page_size`、`status`） |
| `GET /-/survey/releases/<rid>/regions/<region>/observations.csv` | 该地区本版全部明细 CSV |

未知 `release_id` / `region_id` 返回 404 JSON `{"ok": false, "error": ...}`。

服务解析顺序：`datasette._gsb_survey_service`（测试注入）→ 环境变量
`DATASETTE_SURVEY_DB` → 在 `ds.databases` 中自动发现含 `survey_releases`
表的文件库（因此 `datasette serve demos/survey/survey.db` 零配置可用）→
空内存库的空状态页。插件同时在 Datasette 菜单加入“地区调查看板”链接。

## 版本一致性与隔离

- 所有读路径只查 `survey_releases` / `survey_release_persons` /
  `survey_release_conflicts` 快照；签发后这些行永不更新或删除。
- 分页链接、筛选表单与导出 URL 都携带具体 `release_id`；即使翻页期间
  到达新补报并签发 v4，旧版分页/汇总/导出仍读 v1/v2/v3 快照，正在排队的
  旧版查阅不受影响（测试 `test_old_release_unaffected_by_later_conflict`）。
- 一个地区的补报只写入该批自带的地区行；新签发版中未涉及地区的指标与
  旧版逐字一致（测试
  `test_region_supplement_leaves_unrelated_region_unchanged_in_new_release`）。
  跨地区同一人的冲突检测只读取该人的全部签票证据，不依赖其他地区已确认
  汇总。
- 文件库可用 `scripts/survey_demo.py init <path>` 重建；`verify` 与
  pytest 不依赖该二进制文件。

## 交付物位置

- 核心库：`datasette/survey/`（`quantile.py`、`engine.py`、`store.py`、
  `service.py`、`demo.py`、`plugin.py`）
- 模板：`datasette/templates/survey/`（`index.html`、`release.html`、
  `region.html`，无原生弹窗、无外部 JS 依赖）
- 插件注册：`datasette/plugins.py` 的 `DEFAULT_PLUGINS` 增加
  `datasette.survey.plugin`
- 自检脚本：`scripts/survey_demo.py`（`verify` / `init` / `report`，`verify` 含 52 项断言）
- 测试：`tests/test_survey_report.py`（34 项）
- 演示库：`demos/survey/survey.db`（由 `init` 生成，可随时重建）
