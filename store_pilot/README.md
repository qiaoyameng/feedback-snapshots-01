# Store-pilot paired randomization analysis for Datasette

This package implements the store-pilot pilot analysis described by the
GSB1109-PERSONAL-62966 task. The canonical code lives in
`datasette/store_pilot/` (always importable from the editable Datasette
install); the top-level `store_pilot/` directory is a thin re-export surface
for conventional `import store_pilot` usage and the `store-pilot` command.

## Domain model

All tables use the `pilot_` prefix:

- `pilot_versions` — trial versions with an approval cutoff (`as_of`); the old
  approved V1 (`V-2026-09`) is frozen and reopenable, V2 (`V-2026-10`) adds the
  one late signed result.
- `pilot_districts`, `pilot_stores`, `pilot_windows` — business districts,
  stores and observation windows.
- `pilot_pairs` — matched store pairs with two structural slots
  (`side_a_store` / `side_b_store`).
- `pilot_tickets` + `pilot_ticket_allocations` — lottery tickets and the
  legal allocations attached to each ticket with their original chances
  (`probability`) and per-pair direction (`assignment_json`);
  `is_observed=1` marks the drawn allocation. Several pairs in one district
  share a ticket and flip together.
- `pilot_original_assignments` — original random grouping snapshotted per
  version.
- `pilot_actual_assignments` — what stores actually executed (crossover),
  kept separate from the randomized grouping.
- `pilot_signoffs` — signing timeline; a version only sees signed results with
  `signed_at <= as_of`.
- `pilot_observations` — raw observation rows (the 120k-row scale table),
  with district/window/store/pair indexes.
- `pilot_store_window_agg` — materialized per-store/window aggregates refreshed
  by the streaming incremental path.
- `pilot_analysis_runs` + `pilot_pair_results` — persisted main results, so
  Datasette table browsing can read the ticket-checked p-value and every pair's
  status/reason.
- Views: `v_pilot_main_summary`, `v_pilot_pair_effective_results`,
  `v_pilot_incomplete_pairs`, `v_pilot_ticket_registry`.

## Statistics

For each participating (complete) pair `p`,

```
d_p = pass_rate(original treatment store) - pass_rate(original control store)
T_obs = mean(d_p) over participating pairs      # equal weight per pair
```

Each pair gets one vote regardless of observation count. The randomization
space is the Cartesian product of the legal allocations of the tickets that
have at least one participating pair; every pair on a ticket moves with that
ticket's chosen allocation (joint flip). For every feasible allocation `a`,
`T_a` is recomputed with the same equal-pair weighting, and the exact
two-sided probability is the original-chance-weighted tail fraction

```
p_two_sided = sum_{a: |T_a| >= |T_obs| - eps} weight(a) / sum_a weight(a)
```

so allocations equally extreme as the observed one (including the mirrored
draw) are counted. The payload also reports the naive
`legacy_independent_draw` p-value that incorrectly treats shared-ticket
pairs as independent; in the seeded scenario it is `0.03125` for the August
window versus the correct ticket-cluster `0.25`.

In the seeded September window:

- V1 (`V-2026-09`, cutoff `2026-10-08`): `P-WJ-03` / store `S-WJ-03B` is
  excluded with `STORE_RESULT_LATE` (signed `2026-10-12`); 5 participating
  pairs, `T = 0.20`, ticket p = `0.25` (2/8).
- V2 (`V-2026-10`, cutoff `2026-10-16`): the signed result is supplemented;
  all 6 pairs participate, `T = 1.10/6`, ticket p = `0.25` (2/8).
- The August window is byte-for-byte identical between versions; the supplement
  changes only `W-2026-09`.

## Datasette surface

The plugin `datasette.store_pilot_plugin` is registered in
`datasette/plugins.py` `DEFAULT_PLUGINS`, so every `Datasette()` instance and
the `datasette serve` CLI expose (no extra install step in this tree):

- `/-/store-pilot/` — Chinese HTML main-result page with version/window
  switchers, metrics, exclusion reasons, pair results, ticket registry and the
  separate actual-crossover section.
- `/-/store-pilot/analyze?db=store_pilot&window=W-2026-09&version=V-2026-09`
  — full JSON result (omit `db` for auto-discovery; omit `version` to open the
  published formal V1 slice where the late pair is excluded with its reason,
  and pass `version=V-2026-10` for the supplemented new version).
- `/-/store-pilot/pairs`, `.../tickets`, `.../versions`, `.../windows`,
  `.../health` — sliced JSON.
- Alias prefix `/-/pilot/...`.

## Command line

```sh
.venv/bin/store-pilot demo store_pilot.db          # build the narrative DB
.venv/bin/store-pilot analyze store_pilot.db \
    -w W-2026-09 -v V-2026-09                      # human summary
.venv/bin/store-pilot analyze store_pilot.db --json ...
.venv/bin/store-pilot update-district store_pilot.db D01 \
    --rows-file district_d01.csv                   # streaming one-district update
.venv/bin/store-pilot resend store_pilot.db --rows-file all.csv
.venv/bin/store-pilot perf-check --rows 120000     # thresholds + RSS report
```

The same entry points are available as
`python -m store_pilot ...` and `python -m datasette.store_pilot.perf check`.

## Cache isolation

`DrawWindow(db_path, window_id, version_id)` owns a private thread-safe
`WindowCache` (namespace includes window/version); there is no module-level
shared analysis cache. Three concurrent `DrawWindow` sessions for three
independent windows never read each other's entries (covered by
`tests/test_store_pilot_analysis.py::test_three_concurrent_draw_windows_have_isolated_caches`).

## Incremental update performance

`update_district()` deletes/replaces and re-aggregates only the requested
district using SQL `GROUP BY` upserts; rows stream in fixed-size batches and
Python never materializes the 120k rows. The benchmark
(`datasette/store_pilot/perf.py`) runs full-resend and district-incremental
workers as separate processes and asserts:

- incremental end-to-end time < 0.5 × full resend (measured ratio ≈ 0.27 on
  the reference macOS machine);
- incremental worker peak RSS ≤ 96 MiB (measured ≈ 35.5 MiB).

## Verification

```sh
scripts/verify_store_pilot.sh          # 22 acceptance tests + 22 baseline tests
scripts/verify_store_pilot.sh --perf   # + 120k-row benchmark
```
