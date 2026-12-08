# Retiring the old materialized close table

This is the runbook the acceptance rehearses.  It is written for a settlement
close library where:

- an old materialized table `settlement_a` holds several versions of the
  same site/business date (here version 1 = 7 and version 2 = 9);
- the same-name report view reads it indirectly, `daily_close_v -> a_alias
  -> settlement_a`;
- reports that were already issued carry only `(issue_no, business_date)`;
- today's site rule is "latest version", so the view resolves to 9;
- the compatibility library is allowed to hold only the new value, 9;
- historical replays still go through the original view names.

The rule that drives everything else:

> An issued report is reproducible from the version that was **actually read
> when it was issued**, not from today's rule.  The unversioned artefact
> `(issue_no, business_date)` therefore has to be paired, once, with a
> write-once record of what the reader observed.

## 1. What gets recorded, and why the issue number alone is enough

`report_issue` keeps exactly what was issued: `issue_no`, `business_date`.
It must not be widened with a version after the fact, because doing so
rewrites history with today's knowledge.

`report_issue_binding` is the write-once observer record.  For each issued
report it stores the site, the business date, the batch, the version, the
amount, the line count, and a SHA-256 over the detail lines.  It is written
through `report_issue_binding_v`, guarded so that:

- an unknown `issue_no` cannot be bound;
- an `issue_no` cannot be bound to a business date it was not issued for;
- an `issue_no` cannot be bound twice;
- the binding cannot be updated or deleted afterwards;
- the detail digest must be 64 characters.

That is how `(issue_no, business_date)` constrains the version: the lookup
key is the issue number, but the row that is accepted as "the r1 row" is
the batch pinned at issue time, and every other attribute is asserted equal
to that pin.  The issue number never selects a version by itself.

## 2. Historical replay keeps the original view names

The frozen artefact for r1 is a small SQLite file, `hist_r1.db`, containing
only the versions that existed when r1 was issued: the same `site_rule`,
the same `a_alias`/`detail_alias`, the same `daily_close_v`/`detail_report_v`,
and the same rows.  It deliberately does **not** contain `report_issue` or
the binding, so a replay cannot cheat by reading the pin; the view chain and
the row set have to answer the report on their own.

The replay runs in the compatibility library's connection with the snapshot
attached under the schema name `hist_r1`.  The only input is the issue
number; it supplies the business date, and the historical view then picks its
own row set:

```sql
SELECT h.site_id, h.business_date, h.version, h.batch_id, h.amount, h.line_count
FROM report_issue r
JOIN hist_r1.daily_close_v h
  ON h.business_date = r.business_date
WHERE r.issue_no = ?
```

and a detail query derived only from the old business date uses
`hist_r1.detail_report_v` the same way.  No version and no batch is an input,
no current-rule view is involved, and no renamed "historical" table is
invented.  The ledger row (`report_issue`) is read from `main`; every
settlement row behind the report comes from `hist_r1`.

## 3. Migration

1. Build the compatibility library from today's rule.  It gets the latest
   version only (B9 / 9), the same view chain, the same `site_rule`, and the
   issue ledger including the r1 binding.
2. Freeze the per-report snapshot(s) before anything is dropped.
3. Copy the old materialized table into an immutable archive, stamped with
   `retired_at` and `retired_reason`.  Archive tables refuse `UPDATE` and
   `DELETE` through triggers, independently of file permissions.
4. Write `retirement_manifest.json`: per report the issue number, business
   date, bound batch/version/amount/line count/detail digest, the snapshot
   schema and file, and the snapshot SHA-256.

The archive is the fallback for a query that is not tied to a specific
issued report; the snapshots are the authoritative replay source for issued
reports.

## 4. Decommission

Only after the replay has been demonstrated:

1. Drop the report views that reach A, outermost first:
   `daily_close_v`, `detail_report_v`, then `a_alias`, `detail_alias`.
2. Drop `settlement_a` and `settlement_detail` from the live library.
3. Keep `report_issue` and `report_issue_binding`; they are the ledger, not
   the materialization.
4. Keep the archive and snapshots read-only at the filesystem level **and**
   guarded in SQL.  Two independent refusals make an accidental write
   visible either way.

## 5. Recovery

Recovery is a rebuild, not an undo:

1. Create a fresh live library from `settlement_a_archive` and
   `settlement_detail_archive`, dropping the retirement columns.
2. Recreate `site_rule`, `a_alias`/`detail_alias`, and the current views
   exactly as before.
3. Re-run the current-rule query; it must answer 9 again.
4. Re-run the issued replay against the snapshot; it must still answer 7.
5. `retirement_manifest.json` is never edited; if a snapshot digest no
   longer matches, the rollback stops rather than replays a changed history.

## 6. The four evidence questions

The acceptance answers the questions in the order they are asked:

- **Which database did the SQL actually touch?**  Each statement is
  accompanied by SQLite's own answer: `SQLITE_AUTH` events name the schema
  (`main`, `hist_r1`, ...) for every table reached, including tables behind
  flattened views, and `EXPLAIN` cursor openings carry the schema index that
  maps onto `PRAGMA database_list`, which names the physical file.  The
  connection string is never used as proof.  A replay is allowed to read the
  ledger from `main`; the check is that every settlement object it touched is
  in `hist_r1`.
- **How does the issue number constrain the version?**  `issue_no` selects
  the one binding row written at issue time; the replayed row's batch,
  version, amount and detail digest are all asserted equal to it.  The replay
  does not read the bound version as a filter.
- **Are the two result sets a matched pair?**  The header (amount 7) and the
  detail lines of the same batch are checked together: line count, amount,
  and digest.  A header that matches its own detail is the only accepted
  form.
- **Why is "the ordinary query works" not a decommission gate?**  Because a
  compatibility library that keeps only 9 passes today's query and has no
  r1 at all.  The acceptance demonstrates exactly that pair of outcomes in
  the same library, then shows that attaching `hist_r1` is what makes the
  issued replay succeed.

## How to run it

```sh
/usr/bin/ruby acceptance/run_acceptance.rb
```

The system Ruby on macOS has the `sqlite3` binding; the pinned Ruby 4 toolchain
does not.  `run_acceptance.rb` re-execs into the system Ruby when needed.  The
run rebuilds `acceptance/work` from scratch and exits non-zero on any failed
check.  `acceptance/work/checks.json` holds every verdict plus the SQL, the
schema attribution and the VDBE reads behind it.
