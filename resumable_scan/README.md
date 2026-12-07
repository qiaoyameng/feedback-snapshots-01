# Resumable keyset scan of the GitLab project listing

`collector.py` implements a crash-resumable collector that walks the project
listing through python-gitlab, ordered by ascending numeric id
(`order_by=id&sort=asc`) with keyset pagination (`id_after`).

## Protocol

- **Round bound.** Every round starts by capturing the highest currently
  visible id (`order_by=id&sort=desc&per_page=1`) and persisting it as
  `upper_bound`. The round never books ids above it — projects created
  after the round started are left for the next round.
- **Page-granular cursor.** `page_cursor` advances only after a whole page
  has been confirmed. Link `next` URLs are followed inside a single process
  run but are **never persisted**: after a restart they may be expired and
  must not be used to skip unconfirmed projects. A restart re-enters the
  listing with `id_after=page_cursor` and re-reads already confirmed ids,
  which are de-duplicated against `confirmed`.
- **Confirmed vs. observed.** `confirmed` holds ids whose payload was
  stored ("落库") and confirmed; `observed_pending` holds ids actually read
  from the wire but not yet confirmed. The two are always distinguishable
  in `state.json`.
- **Absence receipts.** Only ids in `observed_pending` may receive an
  `absent` receipt, and only after a direct `GET /projects/<id>` answers
  404. Ids never observed (gaps in the id space) get no receipt at all.
  A transient error on that direct GET yields a `pending_review` receipt
  instead; the id stays in `observed_pending` and is retried on a later
  run, while the round's range scan is still marked `complete`.

## Durable artifacts (per state directory)

- `state.json` — restartable progress: `round`, `upper_bound`,
  `page_cursor`, `confirmed`, `observed_pending`, `absent`,
  `pending_review`, `scan_complete`. Rewritten atomically after every
  mutation, so the process may die at any point.
- `receipts.jsonl` — append-only receipts: `confirmed` / `absent` /
  `pending_review` per project, plus one `round` marker per run with
  `range_scan: complete` and the remaining `pending_review` ids.
- `projects.jsonl` — stored project payloads.

## Demo

`demo.py` runs each collection phase as a separate OS process (the crash
is a genuine `os._exit`), against a file-backed fake upstream
(`fake_upstream.py`, reached through a `requests` transport adapter since
this environment cannot bind sockets). The fake upstream issues real
`Link` successor URLs that expire (410 Gone) when the upstream "restarts",
and logs every actual request to `<upstream>/requests.jsonl`.

```sh
python3 resumable_scan/demo.py main        # crash, resume, absence, next round
python3 resumable_scan/demo.py transient   # transient re-check failure
```

Scenario `main` (bound 12; page 1 = 2,4,7; successor page = 9,12; crash
after confirming 4; then 7 is deleted, 13 appears, links expire):

- resume re-reads 2 and 4 (skipped, one receipt each), proves 7 absent via
  `GET /projects/7 -> 404`, confirms 9 and 12, and stops at the bound;
- 13 is booked only by the next round.

Scenario `transient` keeps `GET /projects/7` failing with HTTP 500: 7 gets
a `pending_review` receipt while 9 and 12 confirm normally and the round
marker still reports `range_scan: complete` with `pending_review: [7]`.

Generated output lands in `resumable_scan/_demo_out/<scenario>/`
(`state/` for the collector, `upstream/` for the fake upstream's request
log). `_stubs/` contains a minimal `requests_toolbelt` stand-in for
offline runs; it is only used because the real package cannot be installed
here and python-gitlab imports it at module load time.
