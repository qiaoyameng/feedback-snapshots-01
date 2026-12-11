# Reconciliation toolkit — GSB1109-PERSONAL-63113

Spec-faithful implementation of the paper-slip / incoming-message / coverage
reconciliation scenario from the task prompt.  Pure Python standard library only
(Python 3.10+ for the development venv; the package avoids runtime-only union
syntax so it also imports on older interpreters).

## Run it

```sh
# Full canonical scenario (8 report editions + 200,000-row window library +
# staged-abort/recovery self-check), artifacts under reconciliation_output/
.venv/bin/python -m reconciliation demo --output reconciliation_output

# Inspect any independently openable version
.venv/bin/python -m reconciliation versions --root reconciliation_output
.venv/bin/python -m reconciliation open --root reconciliation_output \
    --id R-MONTH-A-NEW-V2
.venv/bin/python -m reconciliation relationship --root reconciliation_output \
    --id R-MONTH-A-NEW-V2

# Acceptance suite (every number in the prompt is asserted)
.venv/bin/python -m pytest t/unit/test_reconciliation.py -q
```

The same API is available as `import reconciliation` (package) or
`import reconcile` (root shim).

## Requirement trace

| Prompt requirement | Implementation | Acceptance test |
| --- | --- | --- |
| 上午纸面 12，两单 3 和 4，完整覆盖回执；正确版显示实际 7、待补 5，不新增业务订单 | `engine.Reconciler.reconcile_day` status table (`pending_supplement`, gap `12-7=5`); gaps are figures, never orders | `test_faithful_morning_is_7_actual_5_pending_and_adds_no_orders` |
| 下午纸单 7，确收 4，没人确认范围 → 实际 4、范围待核 | `ReportStatus.SCOPE_PENDING` when `scope_confirmed=False`; authoritative `pending=None`, arithmetic gap 3 kept separately | `test_afternoon_is_actual_4_with_scope_pending` |
| 旧对账补出不存在的 5 件订单 | Legacy edition `R-DAILY-00-LEGACY-FABRICATED` keeps `LegacyAdjustment(fabricated=True, qty=5)`; current reports never carry adjustments and never synthesize lines | `test_legacy_fabricated_five_order_is_openable_but_quarantined_from_new_reports` |
| 第三张有效确认后上午 12、待补 0；重复的旧 4 不计；下午仍范围待核 | `Reconciler.dedup_incoming` by `business_key` (winner highest seq/revision); 3+4+5=12, duplicate `MSG-4-OLD-DUP` excluded | `test_third_valid_confirmation_closes_morning_and_drops_duplicate_old_four` |
| 另一张正式纸单版本报 11，三个真实来件保持，报表显示差额冲突，版次各自可打开 | Edition `PAPER-AM-OFFICIAL-11` vs actual 12 → `discrepancy_conflict`, `conflict_delta=+1`; `ReportVersion` JSON files + hashes | `test_official_paper_edition_11_shows_conflict_and_keeps_three_real_items`, `test_daily_versions_each_open_independently_with_stable_hashes` |
| 中断恢复任一版不能把第三张或差额确认两次；采用的纸单版次和实际来件可查 | `VersionRepository` atomic commits + `IdempotencyLedger` keys; staging quarantine on `recover()`; `Provenance` and `coverage_relationship` record adopted edition + evidence ids | `test_interrupted_recovery_replays_without_double_confirmation`, `test_ledger_apply_once_runs_producer_single_time`, `test_service_publish_is_idempotent` |
| 月底两单覆盖 1–20 / 15–31 | `windows.DateWindow` inclusive ranges + intersection 12-15…12-20 | `test_window_intersection_math` |
| 甲单纸面 30、收件 27；10 日原件 4；晚到修订改 6；甲单新版实收 29、待补 1 | `Reconciler.resolve_voucher_revisions` supersedes `D10` r0(4) with r1(6): 27-4+6=29; `R-MONTH-A-OLD-V1` (27/3) and `R-MONTH-A-NEW-V2` (29/1) | `test_slip_a_before_revision_has_27_actual_and_3_pending`, `test_late_revision_supersedes_day10_four_to_six_giving_29_and_1` |
| 乙单不含 10 日，沿用自己的正式版 | `reconcile_slip` scopes by `slip_id` + window; `YI-202612-v1` adopted; D10 absent | `test_slip_b_uses_own_official_edition_excludes_day10_and_keeps_d18_gap` |
| 两单都印 18 日同批票，只有甲单覆盖，乙单有缺口，交集不能标对账确认 | `Reconciler.analyze_overlap` per-slip coverage matrix; `D18-SHARED` A=`covered:COV-A-D18`, B=`missing` → `OverlapResult.confirmed=False` | `test_shared_day18_batch_coverage_is_scoped_and_intersection_is_not_confirmed` |
| 库中 20 万条窗外原消息，只交付窗内凭证，无关时段不能成批读出 | `SQLiteMessageStore.window` pushes `day BETWEEN ? AND ?` with index `idx_messages_day` (verified `EXPLAIN QUERY PLAN`); `InMemoryMessageStore` range search; reconciler only uses the window path | `test_sqlite_window_query_excludes_200000_out_of_window_rows`, `test_inmemory_window_store_uses_bounds_not_full_scan` |
| 暂存中止后打开的每版合计与两张纸单实际覆盖关系可查 | Staging (`stage`/`abort_staging`), atomic `os.replace` commits, `versions/*.json`, `index.json`, `coverage_relationship` | `test_staged_abort_keeps_committed_versions_and_hides_staged_one`, `test_canonical_builder_artifacts_match_every_pinned_number`, `test_cli_demo_versions_open_and_relationship` |

## Artifacts produced by `demo`

- `reconciliation_output/versions/R-*.json` — the eight report editions (legacy,
  faithful, third-confirmation, official-11 conflict, A-old, A-new, B-official,
  intersection), each self-contained and openable.
- `reconciliation_output/summary.json` — every pinned total with both the
  machine status code and Chinese label.
- `reconciliation_output/reconciliation_report.json` — master document with all
  versions, overlap matrix, library stats and recovery check.
- `reconciliation_output/overlap.json`, `window_delivery.json`,
  `recovery_check.json`, `index.json`, `ledger.json`.
- `reconciliation_output/data/messages.sqlite` — 200,000 out-of-window rows plus
  the three in-window original/revision messages.

## Package layout

- `reconciliation/windows.py` — inclusive date windows and intersection.
- `reconciliation/model.py` — immutable domain objects and JSON serialization.
- `reconciliation/engine.py` — dedup, revision supersession, status decision
  table, per-slip scoping and overlap analysis.
- `reconciliation/stores.py` — in-memory and SQLite windowed message stores and
  the 200k-row fixture seeder.
- `reconciliation/ledger.py` — persistent idempotency ledger.
- `reconciliation/repository.py` — version repository with staging, atomic
  commit, quarantine recovery and coverage-relationship views.
- `reconciliation/scenario.py` — the exact narrative fixture world and the
  end-to-end artifact builder.
- `reconciliation/cli.py` / `__main__.py` — command line interface.
- `t/unit/test_reconciliation.py` — 21 acceptance tests.
- `reconcile.py` — top-level re-export shim (`import reconcile`).
