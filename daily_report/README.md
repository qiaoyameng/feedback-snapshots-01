# 日报合并：门店档案 × 上报清单（甲/乙「东站」同名与历史更名）

本目录是对题述业务场景的完整可运行实现：用 Ruby 标准库（无第三方依赖）构建一条确定性的
「门店档案 + 上报清单 → 日报 v1（发财务冻结）→ 甲区历史更名 → 日报 v2 → 定向重发包」流水线，
并把原始请求、正式回执证据、旧财务快照、待核行全部落盘、登记哈希、可重复校验。

- 运行环境：Ruby 3.3（已在 `3.3.12` 验证；仅用 `json/csv/date/time/digest/fileutils/optparse/tmpdir/rbconfig` 标准库）
- 入口：`ruby bin/daily_report <command>`（`bin/daily_report` 自带 shebang，可直接 `./bin/daily_report`）
- 测试：`ruby test/run_tests.rb`（自带断言框架，不依赖 minitest/rspec）

## 一、场景口径（与题面逐条对应）

| 题面要素 | 本实现中的确定性数据 |
| --- | --- |
| 甲、乙两区都有「东站」 | 档案 `MD-JIA-DZ-001`（甲区，地理码 `GEO-JIA-DONGZHAN-01`）与 `MD-YI-DZ-002`（乙区，`GEO-YI-DONGZHAN-02`），名称均为「东站」 |
| 两份正式回执分别有地理标识 | `RCPT-FORMAL-JIA-DZ-20261208`（坐标 23.12911,113.26438）与 `RCPT-FORMAL-YI-DZ-20261208`（22.54309,114.05786），各带 `geo_marker`，分别签收 4 件 / 6 件 |
| 一条来件缺区 | `LR-20261208-011`（原始请求 `district=null`，且无覆盖它的带地理标识正式回执）→ `pending_district_verification` |
| 已发旧日报甲区 4、乙区 6 | v1 快照 `DAILY-REPORT-20261208-V1`（2026-12-08 18:30 发财务）：`MD-JIA-DZ-001` = `LR-...001~004` 共 4；`MD-YI-DZ-002` = `LR-...005~010` 共 6；缺区 1 行单列待核 |
| 后来签了甲区历史更名，指定业务日归到另一家稳定 ID | 签批 `RENAME-JIA-DZ-20261209-01`（2026-12-09 19:40 签署）：`MD-JIA-DZ-001` → 新稳定 ID `MD-JIA-DZ-007`，指定业务日/期间 `2026-12-08` |
| 新版把这 4 件从甲原 ID 转到新 ID，乙仍 6，缺区行继续待核 | v2 `DAILY-REPORT-20261208-V2`：`MD-JIA-DZ-007` = 4（恰为原 001~004，逐条带 `attribution_change`）；`MD-JIA-DZ-001` 下 0；`MD-YI-DZ-002` = 6 不变；`LR-20261208-011` 仍待核 |
| 重开过去发给财务的那一份还能看到旧归属 | v1 写入 `output/archive/finance/` 后只校验不覆盖（归档清单登记 SHA-256）；`ruby bin/daily_report reopen v1` 渲染旧归属，快照字节中不含新 ID |
| 更名晚于几份同日来件入仓 | 4 件甲区来件入仓时间为 2026-12-08 08:12~11:15，均早于签批 2026-12-09 19:40；重发包 `trigger.rename_signed_after_same_day_intake=true` |
| 只重发真正影响的归属和期间 | 重发包仅含 4 条更正（业务日 `2026-12-08`，old→new）；显式排除乙区 6 件、缺区 1 行、范围外期间；选择规则见 `lib/daily_report/rename_engine.rb` |
| 首次未区分的同名行仍须留出原请求与收件证据 | 11 份原始请求与 2 份正式回执原样写入 `output/evidence/`（append-only，字节哈希入 `evidence_manifest.json`）；每个报告行引用 `request_sha256`/`receipt_sha256` 与证据路径；重跑若证据字节变化会抛 `EvidenceConflict` |

## 二、目录结构

```
daily_report/
├── README.md                     # 本说明（需求映射 + 运行/校验）
├── bin/daily_report              # 命令行入口：build / verify / reopen / test / help
├── data/                         # 场景输入（四份 JSON，即题面的档案/清单/回执/更名签批）
│   ├── store_profiles.json       # 门店档案（稳定 ID、同名门店、地理码、更名前后主体）
│   ├── submission_list.json      # 上报清单：11 条同日来件 + 逐字原始请求
│   ├── receipts.json             # 两份带地理标识的正式回执
│   └── rename_orders.json        # 甲区历史更名签批（含指定业务日/期间）
├── lib/daily_report/
│   ├── support.rb                # JSON/哈希/时间/地理距离等无依赖工具
│   ├── evidence_store.rb         # 原始请求与回执的只追加证据库 + 清单
│   ├── resolver.rb               # 档案×清单合并；同名按回执地理标识消歧；缺区转待核
│   ├── report_builder.rb         # 构建 v1 财务版与 v2 更名版（计数、移动、摘要）
│   ├── report_render.rb          # JSON 之外的 CSV / Markdown / 重开文本 / 重发说明渲染
│   ├── rename_engine.rb          # 影响面选择、归属改写、定向重发包与排除清单
│   ├── invariants.rb             # 41 条场景不变量（build/verify/test 共用的权威校验）
│   ├── pipeline.rb               # 端到端编排、冻结快照、产物与运行清单
│   └── cli.rb                    # 子命令
├── test/run_tests.rb             # 21 项断言：端到端、计数、重开、确定性、范围控制、交付目录
└── output/                       # 已生成并通过校验的全部产物（见下）
    ├── run_manifest.json         # 输入/产物哈希与计数总览
    ├── evidence/                 # 11 份原请求 + 2 份回执证据 + evidence_manifest.json
    ├── archive/finance/          # 财务 v1 不可变快照 + archive_manifest.json
    ├── reports/                  # v1/v2 的 JSON、CSV（带 BOM，Excel 友好）、Markdown
    ├── resend/                   # 定向重发包 JSON + 中文重发说明
    └── review/                   # 缺区待核清单 JSON/CSV/Markdown
```

## 三、运行与校验

在仓库根目录（或任意目录，路径会自动定位 `daily_report/`）执行：

```sh
RUBY=/Users/guo/.local/share/mise/installs/ruby/3.3.12/bin/ruby   # 本机 Ruby 3.3.12
$RUBY daily_report/bin/daily_report build        # 重新生成全部产物并执行 41 条不变量
$RUBY daily_report/bin/daily_report verify        # 仅校验 output/（证据哈希、快照冻结、计数、重发范围）
$RUBY daily_report/bin/daily_report reopen v1     # 重开财务旧副本，终端展示旧归属
$RUBY daily_report/bin/daily_report reopen v2     # 重开更名后新版
$RUBY daily_report/test/run_tests.rb              # 21 项断言 + 两次构建逐文件哈希一致性
```

也可直接 `./daily_report/bin/daily_report build`（依赖 PATH 中的 `ruby`）。
流水线使用固定业务时钟 `2026-12-09T20:15:00+08:00`（可用 `--now` 或环境变量 `DAILY_REPORT_NOW` 覆盖），
因此两次构建的全部产物字节级一致（测试第 4 组已验证）；v1 快照与证据库为只追加/只写一次语义，
重复 `build` 不会改写它们，内容不一致时会显式报错而非静默覆盖。

预期关键结果（`verify` 与测试均应全绿）：

- v1：甲 `MD-JIA-DZ-001` = 4（`LR-20261208-001..004`），乙 `MD-YI-DZ-002` = 6（`LR-20261208-005..010`），待核 1（`LR-20261208-011`）。
- v2：甲新 `MD-JIA-DZ-007` = 4，甲原 ID = 0，乙 = 6，待核 = 1；日报覆盖全部 11 件。
- 重发包：4 条更正、影响期间仅 `2026-12-08`；排除乙 6 件与待核 1 行；`corrections_sha256` 自洽。
- 证据：11 请求 + 2 回执哈希全部可核验；v1 快照 SHA-256 与归档清单一致且字节中无新 ID。

## 四、关键设计说明

- **同名消歧不靠名称猜测**：原始请求只写「东站」且 `district=null`。解析器先按名称与「当时已登记」
  过滤出门店候选（v1 时点新 ID `MD-JIA-DZ-007` 尚未注册，天然不可见），再用正式回执的
  `geo_code` 精确匹配门店地理码，并用 Haversine 距离做 1 km 容差复核；命中唯一才归属，否则转待核。
  每个行的 `name_disambiguation` 记录候选 ID、依据、回执与距离。
- **历史更名是带时间与期间范围的映射**：签批单同时给出 `old_store_id/new_store_id`、签署时间与
  `designated_business_dates`。v1 按发送时点冻结旧归属；v2 仅对「业务日在指定期间内且当前挂在
  old ID」的行做改写，并在每行留下 `attribution_change`（含签批 ID 与变更时间）。
- **重发 = 影响面增量，不是整报重发**：`ResendPlanner` 用同一选择谓词生成更正集，并把未受影响的
  乙区组、待核行、范围外期间结构化列入 `excluded`，附上每条更正前后归属与证据哈希。
- **财务副本不可变与证据留存**：v1 JSON 只写一次，归档清单存哈希；`reopen` 只读渲染。
  证据信封保存原始请求/回执的逐字内容与 SHA-256，报告与待核行只引用哈希，形成可审计链路。
- **可替换为真实数据**：保持 `data/*.json` 的 schema（见各文件 `schema` 字段）即可接入真实档案与清单；
  场景断言集中在 `lib/daily_report/invariants.rb` 顶部的约定常量，换数据时同步调整期望或把校验
  改为从签批单/清单动态推导。
