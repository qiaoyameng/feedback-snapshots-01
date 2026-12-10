# Inventory fetch evidence

The inventory team reconciles three vendor APIs whose query parameters mean
different things. This directory contains a small, offline-replayable model of
that reconciliation, built on HTTParty's real request builder.

## Why URLs were not enough

The Ruby client serializes a query before it sends it. Several distinct
business filters end up as the same request line:

| Query hash | Default/JSON request line |
| --- | --- |
| `{category: ["a","b"]}` | `category=a,b` |
| `{category: ["a","b"], date: []}` | `category=a,b` (default) or `category=a,b&date=` (JSON, before the fix) |
| `{category: ["a","b"], date: [""]}` | `category=a,b&date=` |

So "the two URLs look the same" really means "the client dropped the
distinction". Vendor c pairs categories with the date at the same position,
and an empty date (`""`) is not the same filter as a date that was not sent.
Treating equal URLs as one receipt is exactly how one c group goes missing.

`lib/httparty/request.rb` now keeps an empty array out of `JSON_API`
request lines, so `[]` no longer serializes as `key=`. Even so, the inventory
tooling never derives identity from a URL string: it records the exact request
line HTTParty produced and parses that losslessly.

## Model

- `Condition` - a business condition as the inventory team writes it.
- `Requirement` - one provable unit. For a/b it is the condition; for c it is
  one category/date pair (a "group").
- `Unit` - one candidate physical request. It declares which requirements
  sending it actually *proves*; a split intersection carries a requirement but
  proves none.
- `Receipt` - an immutable record of one physical request: exact request line,
  parsed positional params, response payload and body hash.
- `Coverage` - decides whether a receipt's *sent* params prove a requirement.
- `Planner` - picks the fewest requests inside a batch budget.

Vendor semantics used for coverage:

- **a** an intersection is proven only by a request whose category set equals
  the required set. Two single-category questions do not prove `x AND y`.
- **b** a union is proven by any request whose category set contains every
  required category. A wider request can prove a narrower filter.
- **c** categories and dates are zipped by position. A pair is proven only by
  the same category in the same slot with the same date. A category past the
  end of the date array means "unsent", which is distinct from `""`. A pair is
  served only if the response reports its group.

## The three batches

**`batch-c-repair`** - one positional request for three pairs
(`winter@2026-11-01`, `spring@`, `clearance@~`). The recorded response omits
`clearance@~`. Coverage measures that from the body, then redoes only that
group as `category=clearance` (no date parameter at all). The original receipt
stays in history; the repair carries `repair_for`.

**`batch-two-slots`** - two access slots. The correct plan is one vendor-a
intersection request plus one vendor-c pair request: cost 2, complete.
`forced_split` shows the failure mode: splitting a's intersection into two
single-category questions spends both slots, leaves the c pair unexecuted, and
still does not prove `A-1`.

**`batch-stale-cache`** - a prior receipt asked `category=books,music` but
declared only `B-1`. `B-2` is `category=books`, which the old request does
provably cover, but the cache never claimed it. The old result is therefore
usable for `B-1` only; `B-2` needs exactly one new request. Because one union
request can carry both filters, the minimum for this round is 1.

## Run it

Requires Ruby 3.3 and the vendored gems in `.gems`:

```sh
ruby -Ilib demo/replay.rb          # replays from demo/sources, writes demo/run/report.json
ruby -Ilib demo/verify.rb demo/sources/c "/items?category=clearance"
ruby -Ilib test/inventory_fetch_check.rb
```

`demo/sources/<vendor>/manifest.json` maps an exact request line to a body
file. Replay matches byte-for-byte and fails loudly on an unknown line, so
every claim in `demo/run/report.json` can be recomputed from the source
directory without network access. `demo/record.rb` regenerates those sources
and is the only part that models vendor answers.

`test/inventory_fetch_check.rb` runs without RSpec, because this checkout may
not have test gems installed. The same cases are also expressed as RSpec specs
under `spec/inventory_fetch/` for the normal `bundle exec rspec` workflow.
