# daily_report

Daily report that collects **project commits** and **per-reference
observations** from GitLab through the installed `python-gitlab` client,
keeping the two outputs strictly separated and the facts restart-safe.

## Identity and storage contract

* A reference is identified by `(project, kind, full name)` where `kind` is
  `branch` or `tag`.  A branch and a tag with the same name are **different
  references** and each gets its own observation row.  Full names (including
  `/`, e.g. `feature/login`) are preserved.
* For every ref scan the collector resolves the ref once (`branches.get` /
  `tags.get`) and remembers the **starting head** (full SHA) and the start
  page (`1`).  Commit pages are then requested with
  `ref_name=<resolved SHA>` and explicit `page` numbers, so a force-push
  cannot move the chain being collected.
* Every fetched page is persisted as an idempotent `page_batches` row with
  natural key `(round, ref, pinned head, page)` in one transaction together
  with the ordered `observation`, the de-duplicated commits and the
  provenance links.  The scan cursor `last_success_page` is advanced in a
  separate transaction **after** the page is durable.  A crash in that window
  makes restart re-fetch the cursor page; the batch write is a no-op, so
  redelivery never adds commits or attribution.
* Commits are stored once per `(project_key, full SHA)`. 
  `commit_provenance` records, per commit, which ref and which ordered page
  observation obtained it (a commit reached by two refs has two links and
  one catalog row).
* The round's **ending head** (`end_head`) is the head from the last
  successful individual verification of that ref in the round.  Each ref row
  carries `observation_order` (its order among refs this round) and the full
  ordered `observation_sequence` (resolve / list / page / recheck /
  deletion-check with seq numbers).
* Deletion is separated from non-observation: a registry ref missing from the
  roster gets a real `GET`; only HTTP 404 marks it `deleted_confirmed`.
  Transport/5xx failures leave it `unobserved` (the previous head is kept).
* If a pinned continuation page fails after bounded retries, the ref row is
  `partial` with `last_success_page` and a `missing_range`; a fresh head
  re-verification records the current (possibly force-pushed) head as a new
  `head_recheck` observation and as `end_head`.  The pinned old chain is not
  silently switched.

## Outputs

Each run writes `<workdir>/reports/<round-id>/`:

* `report.json` — full structured report (commits + ref observations +
  ordered observation log + HTTP attempts);
* `commits.csv` — one row per project/SHA with `ref_sources` such as
  `branch:release@page2#obs5; tag:release@page2#obs8`;
* `ref_observations.csv` — one row per ref with start/end heads, order,
  status, last success page, missing range and flattened observation seq;
* `daily_report.md` — Chinese human-readable report with the ref observation
  table, confirmed-deletion vs unobserved sections, the commit table with
  sources and the ordered observation log.

The SQLite database is `<workdir>/report.db`; the persistent `refs` registry
(used for cross-round deletion reconciliation) lives in it as well.

## Run against a real GitLab

```sh
.venv/bin/python -m daily_report run \
  --url https://gitlab.example.com \
  --project group/project \
  --token "$GITLAB_TOKEN" \
  --workdir .daily_report_state \
  --per-page 20 --max-attempts 3
```

Use `--round-id <id>` to resume an interrupted round with the same database.
`python -m daily_report report --workdir .daily_report_state` rebuilds the
files from the store.

## Local HTTP sample and acceptance verification

The package ships a scriptable, dependency-free (stdlib `http.server`) GitLab
v4 sample that reproduces the validation scenario:

```sh
# terminal 1: sample server (choose a fixed port or let it print READY port)
.venv/bin/python -m daily_report serve-sample \
  --scenario saga-transient --roster release --port 18080

# terminal 2: the daily report against it
.venv/bin/python -m daily_report run \
  --url http://127.0.0.1:18080 --project 42 \
  --workdir /tmp/dr-demo --per-page 2 --max-attempts 4
```

Scenarios: `saga-transient` (force-push after old page 1; old page 2 fails
503 twice then succeeds; same-named tag unchanged; branch/tag share
`SHARED`/`BASE`), `saga-persistent` (old page 2 always 500; roster `gap`
makes `gone` return 404 and `mystery` return 500), `saga-crash` (for the
crash-window test), and `baseline` (healthy full roster).  Control endpoints
`/__control/{state,roster,fault,arm,reset}` drive the script.

One command runs the complete acceptance (real TCP server + CLI subprocesses
+ a real `os._exit` crash/restart leg and all assertions):

```sh
.venv/bin/python scripts/verify_daily_report.py            # auto TCP/in-process
.venv/bin/python scripts/verify_daily_report.py --mode tcp  # force real HTTP
.venv/bin/python scripts/verify_daily_report.py --mode inprocess
```

In sandboxes where loopback `bind()` is denied, `auto`/`inprocess` runs
`tests/daily_report/`, which drives the *same* `SampleDispatcher` through the
real python-gitlab client via the `responses` transport; the real-TCP test
auto-skips only when bind is unavailable.

## Tests

```sh
.venv/bin/python -m pytest -q -o addopts= tests/daily_report
```

The upstream baseline from `.feedback/README.md` remains green:

```sh
.venv/bin/python -m pytest -q -o addopts= \
  tests/unit/test_gitlab_auth.py tests/unit/test_gitlab.py \
  tests/unit/base/test_rest_manager.py
```

## Layout

| Module | Responsibility |
|---|---|
| `identity.py` | `RefKey`, kind constants, ref spec parsing |
| `gitlab_source.py` | python-gitlab adapter (project/refs/head/pages, 404 mapping) |
| `store.py` | SQLite schema, idempotent page batches, dedup, provenance, cursors |
| `collector.py` | round orchestration, bounded retries, resume, partial/deletion handling |
| `report.py` | report model + JSON/CSV/Markdown writers |
| `sample_server.py` | scriptable local GitLab HTTP sample + transport-independent dispatcher |
| `mock_transport.py` | `responses` transport driving the dispatcher without sockets |
| `cli.py` / `__main__.py` | `run` / `report` / `serve-sample` commands |
