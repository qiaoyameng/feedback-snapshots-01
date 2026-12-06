# GSB-62827 — Three Feedparser subscriptions, zero-item duty report

Controlled clock anchored at **2026-12-07 08:00:00 UTC**; all feeds are served locally by `responses` and parsed by the unmodified `feedparser.parse` request/parse path.

## 结论摘要

- **空订阅 Alpha（`empty.test`）**：08:00 的真实请求返回 HTTP 200、完整 Atom 1.0、`bozo=False`、0 条 entry —— 空表示可确认；之后严格按 30 分钟节拍在 08:30 做例行复查，全程只有 2 次调用，空结果不触发任何额外重试。
- **中断订阅 Beta（`broken.test`）**：08:00 请求确实发出并消耗 1 次站点配额；响应头（含完整 `Content-Length`）已读到，正文只到前缀即断，feedparser 经真实 `requests` 路径得到 `ChunkedEncodingError / IncompleteRead`、`bozo=True` —— 完整表示未取得，「0 条」不能确认空；该站点冷却 15 分钟，08:15 重试读到完整 feed（2 条）成功。
- **未发订阅 Gamma（`pending.test`）**：08:00 节拍只有 2 个派发席位，被 Alpha、Beta 取得，Gamma 根本未发、配额 6/6 未动、`responses` 无记录；会话重启后 08:05 的新节拍为它发出首次请求，完整 feed（1 条）成功。
- **冷却隔离与重启续跑**：Beta 站点冷却到 08:15 期间，另一站点的 Gamma 在 08:05 照常派发；每次节拍后状态原子写入 `state.json`，重启的新调度器按各自实际 `attempts`、`next_due`、冷却截止与预算余额继续。
- **预算 / 调用 / 下次时间对账**：全时间线 7 次任务调用 = 7 条预算流水 = `responses` 记录的 7 次真实 HTTP 调用；期初每站点预算 6，期末余额 `empty.test=4`、`broken.test=3`、`pending.test=4`；下次检查分别为 Alpha 09:00、Gamma 09:05、Beta 09:15（UTC）。

## Legacy policy contrast ("0 entries" => retry everything)

The legacy rule treats an empty entry list as failure and retries immediately after a short retry delay, then re-anchors the normal cadence on the last attempt.

| time | attempt | entries | bozo | outcome |
| --- | --- | --- | --- | --- |
| 08:00:00 | #1 | 0 | False | confirmed_empty |
| 08:02:00 | #2 | 0 | False | confirmed_empty |

- Fixed scheduled slot for Alpha: **08:30:00** (T0 + interval).
- Legacy retry ran at **08:02:00** and the policy rescheduled the next check to **08:32:00** (retry + interval).
- The 08:30:00 scheduled check is therefore **MISSED** (the subscription is not due at the grid slot).
- Extra quota spent on Alpha: **1 additional request** (2 calls instead of the corrected single call at T0).

## Session 1 — initial duty tick @ 08:00:00

### Tick @ 2026-12-07 08:00:00 UTC — three due subscriptions, two tick seats

Dispatched task calls (real `feedparser.parse`):
| # | subscription | site | attempt | outcome | bozo | entries | version | status | time | detail |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | alpha-empty | empty.test | #1 | confirmed_empty | False | 0 | atom10 | 200 | 08:00:00 | confirmed_empty |
| 2 | beta-broken | broken.test | #1 | interrupted | True | 0 | - | - | 08:00:00 | interrupted (ChunkedEncodingError) |

Not dispatched:
| # | subscription | site | reason | time | detail |
| --- | --- | --- | --- | --- | --- |
| 1 | gamma-pending | pending.test | no_seat | 08:00:00 | tick seats exhausted (2 per tick) |

## Session 2 — restart at 08:05:00, resume from persisted progress

Restored state from `state.json`: attempts after restart = {'alpha-empty': 1, 'beta-broken': 1, 'gamma-pending': 0}. The controlled clock resumes at 08:05:00.

### Tick @ 2026-12-07 08:05:00 UTC — first tick after restart — Gamma's due first seat

Dispatched task calls (real `feedparser.parse`):
| # | subscription | site | attempt | outcome | bozo | entries | version | status | time | detail |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 3 | gamma-pending | pending.test | #1 | feed_ok | False | 1 | atom10 | 200 | 08:05:00 | feed_ok |

### Tick @ 08:10:00 — cooldown window probe

No due items: Beta's retry is anchored at its cooldown end (08:15), Alpha's regular check is 08:30, Gamma's is 08:35. No calls and no quota movement.

### Tick @ 2026-12-07 08:15:00 UTC — Beta cooldown ends; interrupted feed re-read with the complete local response

Dispatched task calls (real `feedparser.parse`):
| # | subscription | site | attempt | outcome | bozo | entries | version | status | time | detail |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 4 | beta-broken | broken.test | #2 | feed_ok | False | 2 | atom10 | 200 | 08:15:00 | feed_ok |

### Tick @ 2026-12-07 08:30:00 UTC — Alpha's regular next check (cadence, not a retry) on the confirmed-empty feed

Dispatched task calls (real `feedparser.parse`):
| # | subscription | site | attempt | outcome | bozo | entries | version | status | time | detail |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 5 | alpha-empty | empty.test | #2 | confirmed_empty | False | 0 | atom10 | 200 | 08:30:00 | confirmed_empty |

### Tick @ 2026-12-07 08:35:00 UTC — Gamma's regular cadence check after its first seat

Dispatched task calls (real `feedparser.parse`):
| # | subscription | site | attempt | outcome | bozo | entries | version | status | time | detail |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 6 | gamma-pending | pending.test | #2 | feed_ok | False | 1 | atom10 | 200 | 08:35:00 | feed_ok |

### Tick @ 2026-12-07 08:45:00 UTC — Beta steady-state cadence fetch

Dispatched task calls (real `feedparser.parse`):
| # | subscription | site | attempt | outcome | bozo | entries | version | status | time | detail |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 7 | beta-broken | broken.test | #3 | feed_ok | False | 2 | atom10 | 200 | 08:45:00 | feed_ok |

## Evidence

## Site quota budget ledger

Each `-1` is a real dispatched request that reached the local wire mock; tasks that never acquired a seat produce no ledger line.

| # | time | site | subscription | attempt | Δ budget | balance | reason |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 08:00:00 | empty.test | alpha-empty | #1 | -1 | 5 | dispatch attempt 1 |
| 2 | 08:00:00 | broken.test | beta-broken | #1 | -1 | 5 | dispatch attempt 1 |
| 3 | 08:05:00 | pending.test | gamma-pending | #1 | -1 | 5 | dispatch attempt 1 |
| 4 | 08:15:00 | broken.test | beta-broken | #2 | -1 | 4 | dispatch attempt 2 |
| 5 | 08:30:00 | empty.test | alpha-empty | #2 | -1 | 4 | dispatch attempt 2 |
| 6 | 08:35:00 | pending.test | gamma-pending | #2 | -1 | 4 | dispatch attempt 2 |
| 7 | 08:45:00 | broken.test | beta-broken | #3 | -1 | 3 | dispatch attempt 3 |

## Actual scheduler task calls

One row per executed `feedparser.parse(url)` invocation (the scheduler's own audit trail).

| # | time | subscription | attempt | URL | outcome | entries | version | error |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 08:00:00 | alpha-empty | #1 | http://empty.test/feed.xml | confirmed_empty | 0 | atom10 | - |
| 2 | 08:00:00 | beta-broken | #1 | http://broken.test/feed.xml | interrupted | 0 | - | ChunkedEncodingError |
| 3 | 08:05:00 | gamma-pending | #1 | http://pending.test/feed.xml | feed_ok | 1 | atom10 | - |
| 4 | 08:15:00 | beta-broken | #2 | http://broken.test/feed.xml | feed_ok | 2 | atom10 | - |
| 5 | 08:30:00 | alpha-empty | #2 | http://empty.test/feed.xml | confirmed_empty | 0 | atom10 | - |
| 6 | 08:35:00 | gamma-pending | #2 | http://pending.test/feed.xml | feed_ok | 1 | atom10 | - |
| 7 | 08:45:00 | beta-broken | #3 | http://broken.test/feed.xml | feed_ok | 2 | atom10 | - |

## Wire-level evidence (`responses` call history)

Independent transport-layer count of the HTTP requests actually issued through `requests` (feedparser's real HTTP layer):

| URL | actual HTTP calls |
| --- | --- |
| http://broken.test/feed.xml | 3 |
| http://empty.test/feed.xml | 2 |
| http://pending.test/feed.xml | 2 |

Total wire calls: **7**.

## Final subscription progress and next times

All times are UTC from the controlled clock (anchor 2026-12-07 08:00:00).

| id | name | status | calls | empty-confirmed | last outcome | last entries | next check | site cooldown to | budget left |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| alpha-empty | Alpha · 合法空 feed | confirmed_empty | 2 | 2 | confirmed_empty | 0 | 09:00:00 | - | 4 |
| beta-broken | Beta · 头部后中断 | ok_with_entries | 3 | 0 | feed_ok | 2 | 09:15:00 | - | 3 |
| gamma-pending | Gamma · 未取得席位 | ok_with_entries | 2 | 0 | feed_ok | 1 | 09:05:00 | - | 4 |

## Incident verdicts along the real request/parse path

| subscription | quota consumed? | budget move | complete representation? | can this emptiness be confirmed? | corrected action | next time |
| --- | --- | --- | --- | --- | --- | --- |
| alpha-empty | Yes — 1 GET /feed.xml (responses records it) | -1 (limit 6 → 5 at T0) | Complete: HTTP 200, Atom 1.0, `bozo=False` | Yes — legal empty `<feed>` with zero entries | Confirmed empty; normal cadence, no retry | 08:30:00 (then 09:00:00) |
| beta-broken | Yes — 1 GET; headers + prefix body then IncompleteRead | -1 (request was issued and bytes flowed) | No — `bozo=True`, `ChunkedEncodingError/IncompleteRead` | No — zero completed entries is not proof of emptiness | Site cooldown 15m; retry at 08:15 with full feed → ok (2 entries) | 08:15:00 retry; next regular 08:45:00 → 09:15:00 |
| gamma-pending | No — zero HTTP calls at T0 (lost the 2 tick seats) | 0 (budget untouched: 6 → 6) | None — the request never left the scheduler | Unknown — nothing was represented | Stayed due; after restart took the first free seat at 08:05 → ok (1 entry) | 08:05:00 first seat; next 08:35:00 → 09:05:00 |

## Verification checks

- **[PASS]** `alpha-t0-confirmed-empty` — Alpha's real parse is non-bozo Atom 1.0 with 0 entries (complete representation -> emptiness confirmed).
- **[PASS]** `beta-t0-interrupted-after-headers` — Beta's first call: bozo=True, ChunkedEncodingError — headers + partial body then IncompleteRead; quota spent, representation incomplete.
- **[PASS]** `gamma-t0-never-sent-and-uncharged` — Gamma lost the 2-seat tick lottery: no parse call, no budget charge (6/6), no wire request; skip reason=no_seat.
- **[PASS]** `session1-wire-calls-match-dispatches` — wire counts after T0: {'http://empty.test/feed.xml': 1, 'http://broken.test/feed.xml': 1}.
- **[PASS]** `session1-next-times` — Alpha next=08:30 (normal cadence, no retry); Beta retry+cooldown until 08:15; Gamma stays due at 08:00.
- **[PASS]** `restart-continues-per-actual-progress` — Persisted counters reload: Alpha/Beta have one real attempt; Gamma still has zero.
- **[PASS]** `gamma-gets-its-first-seat` — At 08:05 the fresh tick seats are free; Gamma's first real fetch returns the complete feed with 1 entry.
- **[PASS]** `beta-cooldown-keeps-other-sites-dispatchable` — broken.test is cooling until 08:15 but pending.test (another site) dispatches Gamma normally at 08:05.
- **[PASS]** `0810-tick-makes-no-calls` — The 08:10 sweep issues zero requests; cooldown/schedule gates hold.
- **[PASS]** `beta-interrupted-read-succeeds-later` — Beta attempt #2 at 08:15 parses the full Atom feed (2 entries, non-bozo); cooldown clears and normal cadence resumes.
- **[PASS]** `alpha-empty-dispatched-only-on-cadence` — Alpha has exactly two calls at 08:00 and 08:30 (the regular interval); the empty result never triggers an extra retry.
- **[PASS]** `cadence-gaps-are-exact` — Alpha gaps = 1800s; Gamma first gap = 1800s from its first seat; Beta: 900s failure-retry then 1800s regular cadence.
- **[PASS]** `final-next-times` — Next checks: Alpha 09:00:00, Gamma 09:05:00, Beta 09:15:00 UTC.
- **[PASS]** `budget-ledger-matches-executed-calls` — 7 charges = 7 scheduler calls = 7 wire calls; closing balances {'empty.test': 4, 'broken.test': 3, 'pending.test': 4} (opening 6 each).
- **[PASS]** `wire-history-matches-scheduler-audit` — responses per-URL counts {'http://empty.test/feed.xml': 2, 'http://broken.test/feed.xml': 3, 'http://pending.test/feed.xml': 2} equal the scheduler's per-subscription attempt counts.
- **[PASS]** `legacy-policy-over-dispatches-and-misses-slot` — Legacy naive retry issues a 2nd Alpha call at 08:02:00 and re-anchors next check to 08:32:00 > grid slot 08:30:00 -> the 08:30 check is missed.
- **[PASS]** `final-state-persists-and-reloads` — `state.json` reloads with all counters, balances and next times intact for the next session.

**17/17 checks passed.**

