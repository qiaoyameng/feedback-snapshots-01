# TicketFeed — 带版本快照的工单标签分页（Sequel）

按「已批准标签的最高分」给工单排序并游标分页；每页一次性带回该页每张工单的**全部可展示标签**。
所有工单/标签变更都以带全局生效版号的历史行追加保存，分页凭证内嵌版号与键集边界，
因此首次取页后拿到的凭证可以在**另一个连接（甚至另一个进程）**上续读同一版快照，
后续的分数下调、批准撤销、新工单批准都不会让旧版后续页丢单或重复；新打开的列表从最新版开始。

## 运行验收

```sh
# 在仓库根目录（本机无 sqlite3 Ruby gem、无网络时也能跑）：
ruby ticket_feed/acceptance_test.rb

# 或走仓库自带的 Bundler 环境：
bundle exec ruby ticket_feed/acceptance_test.rb
```

- 若环境装有 `sqlite3` gem，测试直接用真实 gem + Sequel 原生 SQLite 适配器。
- 否则自动回退到 `ticket_feed/support/driver_shim/sqlite3.rb`：一个仅实现 Sequel
  SQLite 适配器所需驱动接口的小垫片，底层调用系统 `/usr/bin/sqlite3` CLI。
  它跑的仍是 **Sequel 真实生成的 SQL + 真实 SQLite 引擎**，只是把 C 绑定换成 CLI 桥接；
  每个查询都是一次独立 CLI 进程/连接，天然验证跨连接可见性。
- 另有 `ticket_feed/support/resume_worker.rb`：在**全新 Ruby 进程**里用凭证续页，
  验收用例通过 `Open3` 拉起它，证明凭证不依赖任何进程内会话。

最近一次本机结果：`3 runs, 118 assertions, 0 failures, 0 errors`。

## 数据模型（源保留生效版号历史）

```sql
-- 全局版号台账；新列表默认 SELECT max(version)
CREATE TABLE feed_versions (
  version INTEGER PRIMARY KEY,
  note    TEXT NOT NULL DEFAULT ''
);

-- 工单事实历史：同一工单每次变更追加一行 (ticket_no, version)
CREATE TABLE feed_ticket_versions (
  ticket_no INTEGER NOT NULL,
  version   INTEGER NOT NULL,
  title     TEXT NOT NULL,
  PRIMARY KEY (ticket_no, version)
);

-- 标签历史：tag_id 是稳定标签身份；改分、批准、撤批准都对同一 tag_id 追加新行
CREATE TABLE feed_tag_versions (
  tag_id      INTEGER NOT NULL,
  ticket_no   INTEGER NOT NULL,
  version     INTEGER NOT NULL,   -- 该行生效的全局版号
  label       TEXT NOT NULL,
  score       INTEGER NOT NULL,
  approved    INTEGER NOT NULL DEFAULT 0,  -- 该版是否处于已批准状态
  displayable INTEGER NOT NULL DEFAULT 1,  -- 是否作为可展示标签下发
  PRIMARY KEY (tag_id, version)
);
CREATE INDEX idx_feed_tag_versions_ticket_version ON feed_tag_versions(ticket_no, version);
CREATE INDEX idx_feed_tag_versions_tag_version   ON feed_tag_versions(tag_id, version);
```

某版 `v` 的实体当前状态 = 该实体所有 `version <= v` 历史行中 `version` 最大的那一行。
撤销批准不是删行，而是在新版追加一行 `approved = 0`；旧版行原样保留，所以旧版分页永远可重放。

`approved` 与 `displayable` 是两个正交开关：

- `approved = 1` 的标签才参与「入选 + 排序证据」；分再高的未批准标签（如题中工单 2 的 999 分标签）不影响排序。
- `displayable = 1` 的标签（含未批准、含已撤批准但仍需展示的标签）全部随详情下发，
  并带回各自的 `approved` 状态与生效版号，前端可如实渲染。

## 排序、入选与键集分页

规范顺序固定为：

```text
sort_score DESC, ticket_no ASC
```

其中 `sort_score` 是该工单在该版**所有已批准标签的最高 score**；同一工单内多条批准标签并列最高分
时，证据取 `tag_id` 最小者（`row_number() OVER (PARTITION BY ticket_no ORDER BY score DESC, tag_id ASC)`），
并把证据标签的 `tag_id` 与 `version` 一并返回（`sort_evidence_tag_id` / `sort_evidence_version`），
便于把「实际返回的详情标签」与「排序采用的那条批准证据」逐条对账。

每页只发两类业务 SQL（外加可选的版号解析）：

1. **排名页查询**：as-of 取最新标签/工单行 → 批准标签窗口排名取 `rn = 1` → 键集边界 →
   `ORDER BY sort_score DESC, ticket_no ASC LIMIT page_size + 1`（多取 1 行判断有无下一页，不发 COUNT）。
2. **标签批量详情查询**：对本页工单号 `WHERE ticket_no IN (...)` 一次取回全部可展示标签，
   在 Ruby 里按 `ticket_no` 分组。

显式指定版号时还会有一次 `feed_versions` 存在性校验；不传版号（新打开列表）时是一次
`SELECT max(version)`。因此**每页 SQL 上限 = 3**（Sequel 适配器在冷连接上可能另有一次
`SELECT sqlite_version()` 特性探测，每连接只发生一次并被缓存，不属于分页装配）。
验收 `test_02` 断言：页大小 2 与页大小 3 的语句数相同（均为 3）、标签查询恒为 1 条 `IN` 批量语句、
`IN` 列表恰好覆盖本页工单——没有按工单逐条查询，也没有拉取分页外工单的明细。

核心排名 SQL 的实际形态（版 10、续页边界 `(score=100, ticket_no=2)`）：

```sql
SELECT ts.ticket_no, ts.title,
       ev.sort_score, ev.evidence_tag_id, ev.evidence_version
FROM (
  SELECT * FROM feed_ticket_versions
  INNER JOIN (
    SELECT ticket_no, max(version) AS ver
    FROM feed_ticket_versions WHERE version <= 10 GROUP BY ticket_no
  ) tl ON feed_ticket_versions.ticket_no = tl.ticket_no
       AND feed_ticket_versions.version = tl.ver
) ts
INNER JOIN (
  SELECT * FROM (
    SELECT ftv.ticket_no AS ticket_no,
           ftv.tag_id    AS evidence_tag_id,
           ftv.version   AS evidence_version,
           ftv.score     AS sort_score,
           row_number() OVER (
             PARTITION BY ftv.ticket_no
             ORDER BY ftv.score DESC, ftv.tag_id ASC
           ) AS rn
    FROM feed_tag_versions ftv
    INNER JOIN (
      SELECT tag_id, max(version) AS ver
      FROM feed_tag_versions WHERE version <= 10 GROUP BY tag_id
    ) tl ON ftv.tag_id = tl.tag_id AND ftv.version = tl.ver
    WHERE ftv.approved = 1
  ) ranked
  WHERE rn = 1
) ev ON ts.ticket_no = ev.ticket_no
WHERE (ev.sort_score < 100
       OR (ev.sort_score = 100 AND ts.ticket_no > 2))   -- 键集续页边界
ORDER BY ev.sort_score DESC, ts.ticket_no ASC
LIMIT 3;                                                    -- page_size + 1
```

向前/向后翻页共用同一套键集条件：

- 向后（下一页）边界 `(s0, n0)`：`score < s0 OR (score = s0 AND ticket_no > n0)`，规范序。
- 向前（上一页）边界：`score > s0 OR (score = s0 AND ticket_no < n0)`，
  先按 `score ASC, ticket_no DESC LIMIT size+1` 取反序结果，再在 Ruby 中反转回规范序。

## 续页凭证

凭证是 `base64url(JSON)`，自包含、无服务端会话：

```json
{"v":10,"s":2,"d":"f","k":[100,2]}
```

- `v`：快照版号（游标自带，优先于调用方传入的 `version`）。
- `s`：页大小；`d`：`f` 向前 / `b` 向后；`k`：边界 `[sort_score, ticket_no]`。
- 因为版号历史永久保留，任何连接/进程拿到 token 都能 as-of 重放同一版；token 被篡改/损坏会抛
  `TicketFeed::InvalidCursor`（验收 `test_03` 覆盖）。

每页响应形如：

```ruby
{
  version: 10,
  page_size: 2,
  items: [
    { ticket_no: 1, title: '工单 1：支付回调超时',
      sort_score: 100, sort_evidence_tag_id: 11, sort_evidence_version: 10,
      tags: [
        { tag_id: 11, label: '支付优先级', score: 100, approved: true,  displayable: true, version: 10 },
        { tag_id: 12, label: '稳定性',     score: 80,  approved: true,  displayable: true, version: 10 },
        { tag_id: 13, label: '文档补全',   score: 30,  approved: false, displayable: true, version: 10 } ] },
    { ticket_no: 2, ... sort_score: 100, sort_evidence_tag_id: 21,
      tags: [ { tag_id: 21, ... score: 100, approved: true  },
              { tag_id: 22, label: '高分但未批准的标签', score: 999, approved: false } ] }
  ],
  next_cursor: "eyJ2IjoxMCwicyI6MiwiZCI6ImYiLCJrIjpbMTAwLDJdfQ",
  prev_cursor: nil,
  has_next: true, has_prev: false
}
```

## 调用方式

```ruby
require_relative 'ticket_feed/lib/ticket_feed'

db = Sequel.connect('sqlite:///path/to/feed.db')   # 也可 postgres://、mysql2:// 等
feed = TicketFeed::Feed.new(db)
feed.create_schema!

# 新打开列表：不传 version，自动取最新版
first = feed.page(page_size: 2)
# 显式钉版（例如后台重放/分享链接）
v10   = feed.page(version: 10, page_size: 2)
# 续页：把上一页的 next_cursor 交给任意连接上的 Feed 实例
next_page = feed.page(cursor: first[:next_cursor], page_size: 2)
# 上一页：用第二页返回的 prev_cursor
prev_page = feed.page(cursor: second[:prev_cursor], page_size: 2)
```

Web 层只需把 `params[:version]`、`params[:cursor]`、`params[:page_size]` 透传给 `Feed#page`，
把返回的 Hash 直接 `to_json` 给前端；`next_cursor`/`prev_cursor` 原样回传即可续页。

## 题设场景与验收对照（`ticket_feed/acceptance_test.rb`）

本机数据：工单 1/2/3 在版 10 的已批准最高分均为 100（并列按工单号 → 1,2,3）；
工单 1 有 3 个可展示标签（#11=100 批准、#12=80 批准、#13=30 未批准）；
工单 2 有 #21=100 批准作为排序证据，另有 #22=999 但未批准的可展示标签；
工单 3 仅有 #31=100 一个批准标签；工单 4 的 #41 在版 10 未批准（不入选）。

| 题设步骤 | 实现/断言 | 实际结果 |
| --- | --- | --- |
| 版 10 取前两张并保留续页凭证 | `test_01` Step 1 | 首页 `[1,2]`；t1 三标签齐全；t2 排序分=100、证据 #21，999 未批标签只在 details；凭证解码 `{v:10,d:f,k:[100,2]}` |
| 版 11：撤 t3 唯一批准标签、调低 t1 分数、批准 t4 | 追加 v11 历史行：#31 `approved=0`；#11 `score=45`；#41 `approved=1,score=90` | 变更全部以新行落历史 |
| 另一连接用版 10 凭证续页，仍取 3 的当时详情、不带 4 | `db2 = Sequel.connect` + `feed2.page(cursor: credential)`，另有独立进程 worker | 续页 `[3]`；t3 证据 #31@v10、详情 #31 `100/approved/v10`（不是 v11 撤销行）；无 t4；独立进程 JSON 同样为 `[3]` |
| 变更后遍历整个版 10 不丢单/不重复 | `all_ticket_numbers(version:10)` 页大小 1/2/3 | 均为 `[1,2,3]`；重读 v10 首页 t1 证据仍 #11@v10=100（看不到 v11 降分） |
| 新版前后页按版 11 入选与顺序核 | 不传 version（解析到 11）+ next/prev 游标往返 | v11 顺序 `[2(100,#21), 4(90,#41), 1(80,#12)]`；首页 `[2,4]`、次页 `[1]`；t1 因 #11 降到 45，证据切换为 #12@v10=80；prev 回到 `[2,4]` 且指纹完全一致，再 next 回到 `[1]` |
| 同一工单一个详情标签未撤、一个已撤，对照详情与排序证据 | 版 12：#12 追加 `approved=0`；#11 保持 v11 行 `approved=1,score=45` | v12 t1 排序分=45、证据 `#11@v11`；详情同时含 #11(`45,+A@v11` 未撤) 与 #12(`80,-A@v12` 已撤，仍下发)；断言证据行与详情中同 tag 的 `version/score/approved` 完全一致，且已批准标签最高分恰为排序分，被撤的 80 分标签未被采用 |
| 每页 SQL 上限、无 N+1、不回传分页外明细 | `test_02` + `QueryCounter` | 每页 3 条；页大小 2→3 语句数不变；标签查询恒 1 条 `IN` 批量且列表只含本页工单 |
| 凭证篡改/非法参数 | `test_03` | 坏 token/坏方向抛 `InvalidCursor`；`page_size` 越界抛 `PageSizeError`；未知版号抛 `UnknownVersion` |

## 实现文件

- `ticket_feed/lib/ticket_feed.rb` — `TicketFeed::Cursor`（凭证编解码）、`TicketFeed::QueryCounter`
  （SQL 计数）、`TicketFeed::Feed`（建表、历史写入、as-of 排名查询、批量标签、游标翻页）。
- `ticket_feed/acceptance_test.rb` — 上述完整场景与预算/边界用例（minitest，可直接运行）。
- `ticket_feed/support/driver_shim/sqlite3.rb` — 离线环境的 sqlite3 驱动 CLI 垫片（仅测试兜底）。
- `ticket_feed/support/resume_worker.rb` — 跨进程续页 worker。

## 生产化备注

- 版号应由单一发号源（如 `feed_versions` 插入 + 事务，或数据库序列）分配；场景里为了严格对应
  题面的 10/11/12 显式写版号。写入变更应与版号登记在同一事务内。
- 查询只用标准 SQL + 窗口函数，Sequel 方言层会处理标识符/分页；PostgreSQL、MySQL 8、SQLite 3.25+ 均可直接运行。
- 游标是无状态键集凭证，适合多副本/多连接；若需要更强的防篡改，可对 token 加 HMAC（载荷仍是明文 JSON）。
- 历史表会增长，可按 `(version)` 归档但不得删除仍可能被旧游标引用的版号行；本方案的快照保证正依赖「源保留有生效版号的历史」。
