# 离线抓取档案（Offline Prometheus scrape bundles）

本目录保存两座工厂客户端**实吐的 Prometheus 文本**（`/metrics` exposition body）的离线抓取，
是合报表唯一的输入证据。所有 `.txt` 都由 `waiting_report/fixtures.py` 调用仓库内的
`prometheus_client.Histogram` 与 `generate_latest()` 真实生成；报表再用
`prometheus_client.parser.text_string_to_metric_families` 把这些文本重读回样本。

## 目录结构

```
offline_scrapes/bundles/
  b01-w1-interval/                 # W1 两站常规桶（旧站毫秒档，无 250ms）
    bundle.json                     # 抓取清单：时刻、站/时段标签、角色、每个 txt 的 SHA-256
    old-mill/2026-12-01/w1/*.txt   # 旧站 00:00 / 00:30 / 01:00 三拍
    new-line/2026-12-01/w1/*.txt   # 新站同窗口三拍（秒桶，含 le=0.25）
  b02-w1-cert250/                  # 旧站晚到的 250ms 认证档（同一 W1 段，6 件）
  b03-w2-break/                    # W2：新站身份换程 + 09:30 缺抓
    old-mill/2026-12-02/w2/*.txt   # 旧站七拍完整、同进程身份
    new-line/2026-12-02/w2/*.txt   # 新站六拍（缺 09:30；09:20 前身份 A，09:40 起身份 B）
  b04-w3-single/                   # W3：仅旧站的单站观测窗（不跨站点）
```

## 文本中的关键事实（可直接用 parser 核对）

- W1 旧站 01:00 终拍：`factory_wait_duration_ms_count = 10`，
  `le="200.0"` 累计 `4`、`le="300.0"` 累计 `8`，没有 250 档。
- W1 新站 01:00 终拍：`factory_wait_duration_seconds_count = 8`，
  `le="0.25"` 累计 `5`。
- b02 认证档：`le="250.0"` 累计 `6`，且 `_count=10`、200/300 档与 b01 一致。
- W2 新站首拍 `_count=0`（身份 `process_start_time_seconds` 对应 09:00 启动），
  尾拍 `_count=9`（新身份对应 09:25 启动的进程）；端点各桶仍递增，
  但 09:20→09:40 跨了身份断点且缺 09:30 一拍。

每个文本还包含客户端标准的 `process_start_time_seconds` 与 `*_created` 样本，
分析器据前者识别进程身份是否连续。

## 重新生成

```sh
.venv/bin/python -m waiting_report.cli generate
```

生成会清空并重写 `offline_scrapes/bundles/`（计数与桶值是确定的；`_created`
样本带生成时刻，属真实客户端行为，不影响任何报表数值）。报表版次按各自
`config/report_spec.json` 中钉住的 bundle 集合重算，因此旧版次始终对应其原始档案。
