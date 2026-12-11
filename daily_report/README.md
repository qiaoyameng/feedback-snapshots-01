# Daily Report Merge

Versioned daily-report assembly for three source kinds:

- meter counts with exact device-group attribution and usage;
- effective quality conclusions whose covered scopes include the selected count scope;
- a shared, versioned display dictionary.

The implementation uses only the Python standard library and SQLite. A published
report is an immutable whole edition: all selected entries, adoption evidence and
calculation references are written in one transaction. Reads of old editions never
join mutable source tables, so later corrections or new dependencies cannot change
an already published report.

## Core semantics

- A new meter count can be issued and queried as `unpublished` before its parent
  report is published.
- Publication selects the newest issued count for the exact report key, date, shift
  and device group, then requires an effective quality conclusion covering that
  count's scope and all required dictionary entries.
- If quality scope coverage is missing, publication raises
  `ReportDependencyNotReady` and leaves the latest published edition unchanged.
- The same `request_id` replays the stored publication and returns
  `already_applied: true`; it never creates a second edition or recalculates reused
  dependencies.
- Quality assessments and dictionary compilation are cached by input fingerprint.
  An A-only correction reuses B's quality calculation and the common dictionary
  calculation; each new entry records the source version and calculation basis.
- Every report entry contains `basis.sources`, including source IDs, versions and
  calculation IDs for meter counts, quality conclusions and dictionary entries.

## Python API

```python
from daily_report import DailyReportService
from daily_report.scenario import run_demo

with DailyReportService("daily-report.sqlite3") as reports:
    reports.upsert_dictionary_entry("device:A", "A 线电表", version=1)
    reports.record_meter_count(
        count_id="CNT-A-NEW",
        report_key="DAILY-2026-12-12",
        report_date="2026-12-12",
        group_code="A",
        device_code="A-1001",
        usage="126.75",
        scope_code="SCOPE-A-BASE",
    )
    reports.record_quality_conclusion(
        quality_id="QC-A-001",
        group_code="A",
        device_code="A-1001",
        scope_code="SCOPE-A-BASE",
        conclusion="pass",
        inspected_at="2026-12-11T16:00:00Z",
        covered_scopes=["SCOPE-A-BASE"],
    )

    plan = reports.build_plan(
        report_key="DAILY-2026-12-12",
        report_date="2026-12-12",
        device_codes=["A", "B"],
        effective_at="2026-12-12T10:00:00Z",
    )
    report = reports.publish_report(
        request_id="REQ-DAILY-A",
        report_key="DAILY-2026-12-12",
        report_date="2026-12-12",
        device_codes=["A", "B"],
        effective_at="2026-12-12T10:00:00Z",
    )

latest = reports.get_report("DAILY-2026-12-12")
first = reports.get_report("DAILY-2026-12-12", version=1)
```

`run_demo("demo.sqlite3")` seeds the A/B story, closes and reopens the database to
simulate duty restoration, publishes the corrected A edition, replays the request,
checks calculation reuse, and demonstrates the scope-coverage wait. It returns a
JSON-serializable `checks` list.

## Command line

```sh
python -m daily_report demo --db demo.sqlite3 --out demo-result.json
python -m daily_report preflight --db daily-report.sqlite3 \
  --report-key DAILY-2026-12-12 --date 2026-12-12 --devices A,B \
  --effective-at 2026-12-12T10:00:00Z
python -m daily_report publish --db daily-report.sqlite3 \
  --report-key DAILY-2026-12-12 --date 2026-12-12 --devices A,B \
  --request-id REQ-DAILY-A --effective-at 2026-12-12T10:00:00Z
python -m daily_report report --db daily-report.sqlite3 \
  --report-key DAILY-2026-12-12 --version 1
python -m daily_report meter --db daily-report.sqlite3 --count-id CNT-A-NEW
python -m daily_report calculations --db daily-report.sqlite3
```

The `--db` option may appear before or after the subcommand.

## Tests

```sh
python -m pytest tests/test_daily_report_merge.py -q
```

The tests use temporary SQLite files and do not require the Tortoise ORM test
database.
