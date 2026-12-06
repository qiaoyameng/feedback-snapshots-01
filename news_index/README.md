# news_index

A small, stdlib-only index that sits beside feedparser output. It keeps tag
*sources* distinct and resolves aliases only inside the tag's exact vocabulary.

The motivating failure: two vocabularies both expose a tag whose display label
is `早报`. Merging on the label collapses the columns and silently trades one
column's historical count for the other's.

## Model

- `TagAssertion` — one tag from one read: `story_id`, actual `vocabulary`
  (`scheme`), source `term`, display `label`, source route, revision and
  `observed_at`.
- `PrimaryKey` — `(vocabulary, term)`. The vocabulary is part of the key, so
  identical terms in different vocabularies never merge.
- `Alias` — scoped to one exact vocabulary. `valid_from` is inclusive,
  `valid_to` is exclusive, and `recorded_at` is when the mapping became known.
  A report at `as_of` never uses an alias recorded later.
- `StoryRevision` — a complete read of one story from one route. Reads
  supersede earlier reads of the same story/route for live counts; old reads
  remain available for audit.

Counts are per `(day, primary key)`, with each distinct story counted once even
if the same tag, or the same story through two routes, reaches the key more than
once. `raw_tag_count` and `duplicate_tags_ignored` expose the difference.

## Report

```python
from news_index.scenario import build_scenario

index = build_scenario()
report = index.report(as_of="2026-12-07", by="published")
print(report.to_dict())
```

The scenario runs the requested sequence:

1. 2026-11-24: two routes ingest the same `早报` label from the standard and
   legacy vocabularies. Stories publish on 11-24, 11-25 and 11-26.
2. 2026-11-28: a rerun of story A repeats its standard tag.
3. 2026-12-01: an alias is recorded for the standard vocabulary only.
4. 2026-12-03: story B's legacy tag is retracted; its standard tag remains.
5. 2026-12-07: a second standard-vocabulary mapping arrives late.

At `as_of=2026-12-07`, `by="published"`:

| day | relations | primary keys |
| --- | --- | --- |
| 2026-11-24 | 2 | `legacy…/columns \| 早报` = 1, `standards…/sections \| 早报晨刊` = 1 |
| 2026-11-25 | 1 | `standards…/sections \| 早报晨刊` = 1 |
| 2026-11-26 | 2 | `legacy…/columns \| 早报` = 1, `standards…/sections \| 早报晨刊` = 1 |

The legacy column keeps its own historical count; the standard column follows
its one-sided alias.

## Backfill

```python
plan = index.recalculation_plan(previous_as_of="2026-12-03", as_of="2026-12-07")
print(plan.days)  # 2026-11-24, 2026-11-25, 2026-11-26
```

`recalculation_plan` compares two report snapshots and returns exactly the days
whose key counts or story membership changed. Because 12-07's mapping changes
the standard key on every day it is active, all three publication days are
flagged.

## Reverse checks

```python
from news_index import PrimaryKey
from news_index.scenario import MORNING_CANONICAL, STANDARD

key = PrimaryKey(STANDARD, MORNING_CANONICAL)
print(index.assertions_for_key(key, as_of="2026-12-07"))
print(index.verify_key(key, as_of="2026-12-07"))
```

`trace()` returns each live assertion together with the alias chain applied to
it; `assertions_for_key()` is the reverse lookup. This makes a newly added
mapping auditable: you can see which assertions it moved and which stories it
brought into a key.

## Run

```sh
.venv/bin/python -m pytest -q -o addopts= tests/test_news_index.py
```
