# Sealed scrape replay diagnostic

Local, replayable diagnostic for temperature / return-rate pairing across
stations. It reads sealed Prometheus scrape originals, pairs the two tables
one-to-one, and reports where the legacy report reused a point that should
have been spent once.

## What "seen" means

The reader uses `prometheus_client.parser` on the archived exposition text, so
each observation carries:

- the sample timestamp field (the device / measurement time, milliseconds);
- the metric name and `station` / `receipt` sample identity;
- the literal value token as captured (a missing reading stays missing).

Nothing is copied from a separate field list. If the capture has no timestamp,
the observation has none; it is never imputed, and values are never imported
from another station.

## Pairing rules

Per station, with tolerance `T`:

1. Only observations with both a measurement timestamp and a finite reading
   are eligible.
2. A pairing is one-to-one: one temperature observation and one return-rate
   observation per point, each used once.
3. Maximise the number of valid pairs first.
4. Among maximisers, minimise the total deviation `sum |t_temperature - t_rr|`.
5. Enumerate every distinct pairing that reaches the same roadmap point. If two
   of them imply different Pearson correlations, the station is reported as
   **ambiguous** and both real pairing tables are attached, each with its
   coefficient traced to the exact receipts that produced it.

Because cardinality leads, a locally nearest greedy step can never drop an
observation that a full pairing could have kept. This is the case in
`two_point` (10/12 against 11/13, tolerance 1) where only pairing all four
preserves both actual observations, and in `greedy_gap` where the best
deviation (0.15 s) is a one-pair dead end while the optimum keeps two pairs at
0.95 s total.

## Evidence classes

- **Paired**: eligible and consumed by the selected pairing.
- **Unpaired**: eligible but left out; the report states why (tolerance,
  higher-cardinality outbidding, or used only by another equally compliant
  candidate).
- **Pending evidence**: visible in the scrape window but not usable for
  pairing. This covers rows that have a scrape time but no measurement time,
  and rows whose reading is missing/non-finite. They are listed separately and
  held out; they are never filled from another station.

Independent retests are observations of the same source at the same timestamp
with different readings. They stay distinct; the report shows which candidate
selects which retest.

## Legacy comparison

`legacy.py` reproduces the old report: for each return-rate point it takes the
nearest temperature point inside the window and permits the same temperature
point to be reused when windows overlap. The report prints:

- the legacy input rows;
- each legacy pair, marking reused temperature points;
- `distortion_locations`: every return point whose legacy temperature differs
  from the genuine one-to-one partner, plus every reused temperature point.

Reuse is what makes the legacy coefficient depend on an observation count that
does not exist.

## Reproducibility

`report_digest()` hashes conclusion-bearing content only (station, pair count,
total deviation, per-candidate coefficient and witness digest, pending rows and
their reasons, retests). Physical member order and line order do not enter it,
so re-sending the same sealed scrape with shuffled order reproduces the digest
bit-for-bit. `verify --against` checks exactly this.

Sealed captures are tar archives containing `manifest.json` (capture id,
scrape times, tolerance, diagnostic version, optional `history`) and `*.prom`
exposition members. `load_capture(..., expected_sha256=...)` rejects a mutated
archive. A history re-issue is the same sealed original under a later seal with
the original version and tolerance in `manifest["history"]`; replaying it must
reproduce the original digest.

## Commands

```sh
# one command: build fixtures, run tests, render reports, verify replays
tools/scrape_pair_diag/run.sh

# or directly (repository root)
PYTHONPATH=tools .venv/bin/python -m scrape_pair_diag report \
    tools/scrape_pair_diag/fixtures/sealed/worked-example.tar --json out.json

PYTHONPATH=tools .venv/bin/python -m scrape_pair_diag verify \
    tools/scrape_pair_diag/fixtures/sealed/worked-example-shuffled.tar \
    --against tools/scrape_pair_diag/fixtures/sealed/worked-example-reference.json
```

`--tolerance` overrides the manifest tolerance; leaving it out replays the
capture's own recorded tolerance.

## Worked example (`equivalence`)

Temperature receipts `T-A10=20` and `T-B10=21` are independent retests at
10 s; `T-C12=24`, `T-D14=30`. Return receipts `R-A11=50`, `R-B13=60`,
`R-C15=70`. Both candidates reach 3 pairs at 3.0 s total deviation:

- candidate 0: `T-A10, T-C12, T-D14` → r = 0.993399
- candidate 1: `T-B10, T-C12, T-D14` → r = 0.981981

The diagnostic reports the ambiguity rather than silently choosing one, and
gives both tables with their receipts. The legacy report happens to reproduce
candidate 0, but that agreement is incidental to its tie-break, not evidence of
a unique answer.
