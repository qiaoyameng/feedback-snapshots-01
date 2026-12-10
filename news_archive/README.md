# News Archive Versioned Navigation

A self-contained Python implementation of the news-archive delivery problem described by the task. It uses the repository's `html5lib` parser/serializer to complete one shared navigation fragment differently in table and ordinary article-body contexts.

## Core guarantees

- The same raw navigation fragment is rendered for `table` and `body` contexts. Relative links are resolved against the context base URL; a link marked with `data-nav-context` only becomes a complete link in its matching context.
- Same-name articles are distinguished by `(article, version)`. New and old drafts retain separate navigation edges and exact body versions.
- Navigation deliveries and body-index deliveries have independent append-only histories. Every arrival is retained, including stale or duplicate deliveries.
- Navigation state applies monotonically by source revision. A late old navigation revision is recorded but cannot replace a newer public navigation.
- While new navigation points to v2 but only the exact v1 body index/body is available, the public catalog and `open_article()` still return v1. The v2 entrance appears only in `preview_catalog()`.
- A public version is created only when the body index exists and the exact body digest is present in `BodyStore`.
- Publication reconciliation is per article and column. A waiting economy-column article does not block a confirmed technology-column article in the same batch.
- `publication_history()` and `open_article(article, version)` reopen published content with the frozen navigation revision/edges and exact body version. Channel histories also support `state_at(seq)` and `snapshot_for_target(...)` replay.

## Modules

- `news_archive/model.py`: immutable delivery, edge, index, body, and record models plus digest helpers.
- `news_archive/history.py`: `NavigationHistory`, `BodyIndexHistory`, and `BodyStore`.
- `news_archive/rendering.py`: context-aware `html5lib` fragment resolution and complete archive-page rendering.
- `news_archive/archive.py`: `NewsArchive` coordinator, public/preview catalogs, publication log, batch and reopen APIs.
- `news_archive/scenario.py`: deterministic end-to-end timeline for the required out-of-order scenario.
- `test_news_archive.py`: `unittest`/pytest-compatible regression tests at the repository root.

## Run the scenario

From the repository root:

```sh
.venv/bin/python -m news_archive
```

The demo also remains available as `.venv/bin/python -m news_archive.scenario`. It walks through the final state and prints the public catalog, empty preview catalog, historical v1 reopen, current v2 reopen, rendered page size, and stale-navigation application result.

For point-in-time replay across the two independent logs, use `reopen_at(article, version, navigation_seq=..., body_index_seq=...)`; sequence numbers are the append positions returned by each channel's `DeliveryRecord.seq`.

To inspect an intermediate state:

```python
from news_archive.scenario import build_demo_archive

archive = build_demo_archive("nav_arrived")
print([(p.article, p.version) for p in archive.public_catalog()])
print([(e.article, e.version, e.status) for e in archive.preview_catalog()])

old_article = archive.open_article("annual-review", version=1)
print(old_article.body.text, old_article.navigation_revision)
```

Available stages are `initial`, `nav_arrived`, `technology_ready`, `economy_ready`, and `late_deliveries`.

## Run tests

```sh
.venv/bin/python -m unittest test_news_archive -v
```

or with the repository's pytest environment:

```sh
pytest -q test_news_archive.py
```

## Example custom delivery

```python
from news_archive import (
    BodyIndexDelivery,
    BodyIndexEntry,
    NewsArchive,
    NavigationDelivery,
    NavigationEdge,
    digest_text,
)

archive = NewsArchive()

old_nav = NavigationDelivery(
    revision=1,
    edges=(NavigationEdge("a-v1", "story", 1, "旧稿", "story/v1"),),
)
archive.receive_navigation(old_nav)

body = "Exact old article body"
old_index = BodyIndexDelivery(
    revision=1,
    entries=(
        BodyIndexEntry(
            article="story",
            version=1,
            column="news",
            digest=digest_text(body),
            location="archive://story/v1.html",
            body=body,
        ),
    ),
)
archive.receive_body_index(old_index)

assert archive.open_article("story").version == 1
page = archive.render_public_page("story")
```

The implementation intentionally keeps the coordinator independent of a database or network exchange; the delivery objects model the two exchange channels and their histories are the audit/replay source.
