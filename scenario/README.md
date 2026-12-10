# 题面全场景夹具（GSB1109-PERSONAL-63048）

这些 HTML/JSON 把题面叙述固化为可执行场景，配合 `../tests/test_stockref.py`
逐条断言。运行命令见 `../stockref/README.md`。

## 时间线与预期

| 时刻 | 输入状态 | 预期出件 |
| --- | --- | --- |
| `t0-duplicate` | 甲片段中 `dup-ref-a`、`dup-ref-b` 同为正式候选 | `prep-a`、`prep-b` 为 `pending_review/duplicate_official`，链路给出两份候选；`cycle-card` 为 `pending_review/cycle`；其余 5 张确认 |
| 事件 e1 | `dup-ref-a` 暂时撤回（`events/withdraw-dup-ref-a.json`） | 唯一有效候选 `dup-ref-b`（库存 26）；两张预备卡恢复 `confirmed`；仅 `cycle-card` 待核 |
| `t1-withdrawn` / current | 清单已回放 e1 | 8 张卡：7 确认（其中 7 张带库存）、1 待核（循环） |
| 增量重核 | 以 t0 为基线应用 e1 | 受影响集合恰好 `[prep-a, prep-b]`，只重算这 2 张；乙 `s4=77`、乙旧卡 `3`、甲表内 `s4=41`、甲旧卡 `7`、片段新卡 `5` 均沿用原结果 |

## 文件

- `bundle.json` — 三来源清单（甲整页、甲增量片段、乙整页）、事件与状态截面。
- `sources/jia-page.html` — 甲的整页：
  - `old-ledger-01`：无 `data-stock-ref` 的旧卡，卡面库存 7；
  - `prep-a` / `prep-b`：之前准备发布的两张甲卡，共同引用片段标识 `dup-ref`；
  - `cycle-card` → `cyc-a` → `cyc-b` → `cyc-a` 循环链；
  - 表格内正式说明 `s4`（候选 `jia-s4-in-table`，库存 41）被 html5lib foster
    到 `<table>` 外（构树后是 `<main>` 中 table 的前一个兄弟节点），来源仍为甲整页；
  - 甲同名卡 `s4` 引用该说明。
- `sources/jia-frag-release.html` — 甲的独立增量片段 F-02：
  - 同一标识 `dup-ref` 的两份正式说明 `dup-ref-a`（库存 20，后撤回）与
    `dup-ref-b`（库存 26，撤回后实际有效）；
  - `frag-new-card` 与片段内 `frag-note-1`（库存 5），出处标记为片段，不受变化影响。
- `sources/yi-page.html` — 乙的整页：不同的正式 `s4`（候选 `yi-s4-own`，库存 77）
  与乙同名卡 `s4`，以及无引用旧卡 `yi-plain-01`（卡面库存 3）。
- `events/withdraw-dup-ref-a.json` — 撤回事件。
- `out/` — 用本工具生成的示例出件（`report-t0.json`、`report-t1.json`、
  `recheck.json`），内容与测试断言一致；可随时用 CLI 重新生成。

## 重新生成示例出件

```sh
cd <workspace>
.venv/bin/python -m stockref report scenario/bundle.json --as-of t0-duplicate \
  -o scenario/out/report-t0.json
.venv/bin/python -m stockref report scenario/bundle.json --as-of t1-withdrawn \
  -o scenario/out/report-t1.json
.venv/bin/python -m stockref recheck scenario/bundle.json \
  --event scenario/events/withdraw-dup-ref-a.json --baseline-as-of t0-duplicate \
  -o scenario/out/recheck.json
```
