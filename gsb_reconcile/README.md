# Vendor HTML reconciliation

`gsb_reconcile` converts paginated vendor HTML sheets into a regional,
record-level manifest. It is built on html5lib's tree builder and keeps the
vendor's physical layout: merged cells, page breaks, table groups, repeat
previews and withdrawal rows.

## What it produces

The converter is intended for vendor HTML that encodes region and model by
merged cells and repeats the next page's rows at the bottom of a page. It
answers three practical questions per record: what quantity is currently
confirmed, which physical cell supplied it, and whether it is still unresolved.
Unresolved records do not stop the remaining rows from publishing.

## Run

From the repository root:

```sh
.venv/bin/python -m gsb_reconcile.cli \
  --source fixtures/sheet_a_base.html \
  --source fixtures/sheet_a_supplement.html \
  --out reconcile.json \
  --manifest-out region-manifest.json \
  --pages-out pages.json \
  --unresolved-out unresolved.json \
  --summary
```

Each `--source` may be suffixed with explicit delivery metadata when the HTML
does not carry it:

```sh
--source 'sheet.html|received_at=2026-11-02T08:00:00Z|version=2026-11-02-B4'
```

`--baseline prior.json` attaches an older report without allowing the new
round to rewrite or zero it. `--cutoff` can be repeated to replay deliveries at
distinct receipt boundaries:

```sh
.venv/bin/python -m gsb_reconcile.cli \
  --source fixtures/sheet_f_published_cutoffs.html \
  --source fixtures/sheet_f_supplement_day2.html \
  --source fixtures/sheet_f_supplement_day3.html \
  --cutoff 2026-11-01T23:00:00Z \
  --cutoff 2026-11-02T23:00:00Z \
  --cutoff 2026-11-03T23:00:00Z \
  --out published.json \
  --manifest-out published-manifest.json \
  --pages-out published-pages.json
```

When no `--cutoff` is supplied, one cutoff is emitted per distinct delivery
timestamp. Each entry includes `included` and `excluded` page identities, so the
comparison is tied to actual publication, not just wall-clock time. Adding
`--cutoff-report-out cutoffs.json` writes the full snapshots, record-level
diffs between consecutive cutoffs, and a monotonicity check.

## Outputs

- `reconcile.json`: documents, pages, grids, every parsed row with field-level
  provenance, per-record facts, unresolved records, and cutoffs.
- `region-manifest.json`: compact totals, per-region rows, blank and withdrawal
  origins, and unresolved sources. It is plain JSON and can be reopened without
  the original HTML.
- `pages.json`: the span-aware page/grid bundle. `coverage` counts explicit and
  inherited slots by field, and each grid lists the anchor cell and source row
  for every slot. Every slot is either `explicit` or `inherited`; an inherited
  slot names the anchor cell that supplied it.
- `unresolved.json`: only the records that are blocked, with their retained
  quantity and origin. The command exits 0 when legal rows exist; unresolved
  records are reported instead of aborting the run.

## Expected totals

The repository fixtures produce:

- A sheet: `南区` 7 (`R-100` blank + 4, `R-101` 3), `北区` 5.
- B sheet: `南区` 3, with `R-300` held at 3 and both 4 and 6 named as
  conflicting supplement sources; `R-400` stays blank.
- History sheet: `南区` 7 with `R-500` retained at 3 and `R-502` still 4 from the
  prior report.
- Withdrawal sheet: `南区` 9 with `R-601` filled to 4 and both unsigned or
  mismatched withdrawal attempts held as unresolved; `北区` 12 with `R-700`
  5 + 1.

## Semantics

- A record is `(region, model, record_id)`. Row-level `data-region`, `data-model`,
  `data-record`, `data-qty`, and `data-status` attributes count as explicit
  values and are traced to the row attribute rather than the grid cell. A supplement updates that record
  instead of creating another one.
- A blank quantity stays `null`. A later supplement may fill it; a blank with no
  supplement remains blank and keeps its written cell as `blank_origin`.
- Merged-cell coverage is clamped to a single direct table group (`tbody` /
  `thead` / `tfoot`). It never leaks across the group boundary, the page
  boundary, or a continuation switch.
- A row that only repeats the next page is ignored (`class="preview"` or
  `data-preview="1"`). A page delivered twice contributes no new record.
- A conflict retains the first base (or the prior report) and marks only that
  record. Other records still publish, and the record stays in `unresolved`.
- A withdrawal is effective only when it carries a dedicated marker
  (`data-withdraw`, `data-withdraw-marker`, or the exact text 正式撤回 / 完整退回)
  and the named target version matches the publication signature. A bare reuse
  of the same record id is not a withdrawal.
- A cutoff is a replay of the same fact set under `received_at <= cutoff`.
  Consequently, a later cutoff never lowers a confirmed number, rewrites a
  prior report, or changes a blank into zero.

## Tests

```sh
python3 -m pytest gsb_reconcile/tests/test_reconcile.py -q -p no:rerunfailures
```

The rerun-failures plugin is disabled here because this sandbox denies its
local socket; it is unrelated to the converter.

The suite covers the A sheet (blank + 3, supplement 4, North 5), the B sheet
(3 vs 4 vs 6 conflict), blanks that stay blank, pre-base supplements, prior
reports, group-boundary clamping, continuation pages, preview rows, formal
withdrawals, and cutoff monotonicity.

## Fixtures

| Fixture | Purpose |
| --- | --- |
| `sheet_a_base.html`, `sheet_a_supplement.html` | South A 7 / North A 5; blank and 3; supplement 4 |
| `sheet_b_conflict.html`, `sheet_b_supplement_4/6.html` | one record number, 4 and 6 arrive together |
| `sheet_c_repeat_preview.html` | page-end repeat preview |
| `sheet_d_groupboundary.html` | tbody boundary, continuation page, independent North row |
| `sheet_e_same_number_base.html`, `sheet_e_same_number_return*.html` | same-number full return with/without versioned marker |
| `sheet_f_published_cutoffs.html` + day 2/3 supplements | different delivery cutoffs |
| `history_*.html`, `history_baseline.json` | supplement before page 1 and prior report 4 |
| `withdraw_base/supplement/unversioned.html` | inherited quantity, formal withdrawal, unsigned page |
| `supp_first_base/supplement.html` | supplement-first blank row still retains origin |
