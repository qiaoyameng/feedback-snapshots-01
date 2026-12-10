from __future__ import annotations

import unittest

import html5lib

from news_archive import (
    BodyIndexDelivery,
    BodyIndexEntry,
    BodyIndexHistory,
    DigestMismatchError,
    NavigationContext,
    NavigationDelivery,
    NavigationEdge,
    NavigationHistory,
    NewsArchive,
    UnknownArticleError,
    digest_text,
    render_navigation,
)
from news_archive.scenario import (
    ANNUAL_ARTICLE,
    DEMO_BATCH_ID,
    ECONOMY_COLUMN,
    RELEASE_ARTICLE,
    TECHNOLOGY_COLUMN,
    build_demo_archive,
)


def make_entry(
    article: str,
    version: int,
    column: str,
    body: str,
    *,
    revision: int = 1,
    batch_id: str | None = None,
    digest: str | None = None,
) -> BodyIndexEntry:
    return BodyIndexEntry(
        article=article,
        version=version,
        column=column,
        digest=digest or digest_text(body),
        location=f"archive://{article}/v{version}.html",
        batch_id=batch_id,
        body=body,
        revision=revision,
    )


def make_edge(
    article: str,
    version: int,
    *,
    edge_id: str | None = None,
    revision: int = 1,
    column: str = "general",
    context: str | None = None,
    href: str | None = None,
) -> NavigationEdge:
    return NavigationEdge(
        edge_id=edge_id or f"edge-{article}-v{version}-r{revision}",
        article=article,
        version=version,
        label=f"{article} v{version}",
        href=href or f"{article}/v{version}",
        column=column,
        context=context,
        revision=revision,
    )


class ContextAwareNavigationTests(unittest.TestCase):
    fragment = """
    <nav class="shared-nav">
      <a href="news/annual">普通导航链接</a>
      <a data-nav-context="body" href="body-only">仅正文区完整</a>
      <a data-nav-context="table" href="table-only">仅表格区完整</a>
    </nav>
    """

    def test_same_fragment_resolves_relative_links_by_context(self) -> None:
        table_context = NavigationContext("table", "https://archive.example/table/")
        body_context = NavigationContext("body", "https://archive.example/articles/")

        table_navigation = render_navigation(self.fragment, table_context)
        body_navigation = render_navigation(self.fragment, body_context)

        self.assertIn('href="https://archive.example/table/news/annual"', table_navigation)
        self.assertIn('href="https://archive.example/articles/news/annual"', body_navigation)
        self.assertIn('data-nav-context-rendered="table"', table_navigation)
        self.assertIn('data-nav-context-rendered="body"', body_navigation)

    def test_context_specific_link_is_incomplete_in_other_context(self) -> None:
        table_navigation = render_navigation(
            self.fragment, NavigationContext("table", "https://archive.example/table/")
        )
        body_navigation = render_navigation(
            self.fragment, NavigationContext("body", "https://archive.example/articles/")
        )

        self.assertIn('href="https://archive.example/table/table-only"', table_navigation)
        self.assertNotIn('href="table-only"', table_navigation)
        self.assertIn('data-nav-state="incomplete-context"', table_navigation)
        self.assertIn('aria-disabled="true"', table_navigation)

        self.assertIn('href="https://archive.example/articles/body-only"', body_navigation)
        self.assertNotIn('href="body-only"', body_navigation)
        self.assertIn('data-nav-state="incomplete-context"', body_navigation)
        self.assertIn('aria-disabled="true"', body_navigation)

    def test_rendered_fragment_is_valid_html5_tree(self) -> None:
        rendered = render_navigation(
            '<nav><a href="a">A</a></nav>',
            NavigationContext("body", "https://example.test/articles/"),
        )
        tree = html5lib.parseFragment(rendered)
        anchors = [
            element
            for element in tree.iter()
            if element.tag == "{http://www.w3.org/1999/xhtml}a"
        ]
        self.assertEqual(len(anchors), 1)
        self.assertEqual(anchors[0].attrib["href"], "https://example.test/articles/a")


class DeliveryHistoryTests(unittest.TestCase):
    def test_navigation_history_replays_arrival_points_with_monotonic_guard(self) -> None:
        history = NavigationHistory()
        old_delivery = NavigationDelivery(1, (make_edge("story", 1, revision=1),))
        new_delivery = NavigationDelivery(2, (make_edge("story", 2, revision=2),))
        late_old_delivery = NavigationDelivery(1, (make_edge("story", 1, revision=1),))

        first = history.receive(old_delivery)
        second = history.receive(new_delivery)
        third = history.receive(late_old_delivery)

        self.assertTrue(first.applied)
        self.assertTrue(second.applied)
        self.assertFalse(third.applied)
        self.assertIn("stale navigation revision", third.note)
        self.assertEqual(history.state_at(1).revision, 1)
        self.assertEqual(history.state_at(2).revision, 2)
        self.assertEqual(history.state_at(3).revision, 2)
        self.assertEqual(history.current.edges[0].version, 2)
        self.assertEqual(history.snapshot_for_target("story", 1).revision, 1)
        self.assertEqual(history.snapshot_for_target("story", 2).revision, 2)

    def test_body_index_history_keeps_every_delivery_and_replays_versions(self) -> None:
        history = BodyIndexHistory()
        old_entry = make_entry("story", 1, "news", "old body")
        new_entry = make_entry("story", 2, "news", "new body", revision=2)
        late_old_entry = make_entry("story", 1, "news", "old body", revision=1)

        history.receive(BodyIndexDelivery(1, (old_entry,)))
        history.receive(BodyIndexDelivery(2, (new_entry,)))
        history.receive(BodyIndexDelivery(1, (late_old_entry,)))

        self.assertEqual(history.state_at(1).entry_for("story").version, 1)
        self.assertEqual(history.state_at(2).entry_for("story").version, 2)
        self.assertEqual(history.state_at(3).entry_for("story").version, 2)
        self.assertEqual(history.find_entry("story", 1).digest, old_entry.digest)
        self.assertEqual(history.find_entry("story", 2).body, "new body")


class ArchivePublicationTimelineTests(unittest.TestCase):
    def test_new_navigation_with_old_index_keeps_public_old_article(self) -> None:
        archive = build_demo_archive("nav_arrived")

        public_versions = {
            (publication.article, publication.version)
            for publication in archive.public_catalog()
        }
        self.assertEqual(
            public_versions,
            {
                (ANNUAL_ARTICLE, 1),
                (RELEASE_ARTICLE, 1),
            },
        )

        annual = archive.open_article(ANNUAL_ARTICLE)
        self.assertEqual(annual.version, 1)
        self.assertIn("旧正文", annual.body.text)
        self.assertEqual(annual.navigation_revision, 1)

        previews = {(entry.article, entry.version): entry.status for entry in archive.preview_catalog()}
        self.assertEqual(previews[(ANNUAL_ARTICLE, 2)], "waiting_for_body_index")
        self.assertEqual(previews[(RELEASE_ARTICLE, 2)], "waiting_for_body_index")

    def test_ready_column_publishes_without_waiting_for_other_column(self) -> None:
        archive = build_demo_archive("technology_ready")

        public = {
            publication.article: publication
            for publication in archive.public_catalog()
        }
        self.assertEqual(public[ANNUAL_ARTICLE].version, 1)
        self.assertEqual(public[ANNUAL_ARTICLE].column, ECONOMY_COLUMN)
        self.assertEqual(public[RELEASE_ARTICLE].version, 2)
        self.assertEqual(public[RELEASE_ARTICLE].column, TECHNOLOGY_COLUMN)
        self.assertIn("已确认的新正文", public[RELEASE_ARTICLE].body.text)

        preview = archive.preview_catalog()
        self.assertEqual(len(preview), 1)
        self.assertEqual(preview[0].article, ANNUAL_ARTICLE)
        self.assertEqual(preview[0].version, 2)
        self.assertEqual(preview[0].status, "waiting_for_body_index")

        technology_catalog = archive.public_catalog(column=TECHNOLOGY_COLUMN)
        self.assertEqual([item.article for item in technology_catalog], [RELEASE_ARTICLE])
        economy_catalog = archive.public_catalog(column=ECONOMY_COLUMN)
        self.assertEqual([item.article for item in economy_catalog], [ANNUAL_ARTICLE])

    def test_late_old_navigation_does_not_roll_back_published_new_version(self) -> None:
        archive = build_demo_archive("late_deliveries")

        public = {
            publication.article: publication.version
            for publication in archive.public_catalog()
        }
        self.assertEqual(public, {ANNUAL_ARTICLE: 2, RELEASE_ARTICLE: 2})
        self.assertEqual(archive.preview_catalog(), ())

        navigation_records = archive.navigation.records
        late_navigation = navigation_records[-1]
        self.assertEqual(late_navigation.revision, 1)
        self.assertFalse(late_navigation.applied)
        self.assertEqual(archive.navigation.current.revision, 2)

        old_annual = archive.open_article(ANNUAL_ARTICLE, version=1)
        current_annual = archive.open_article(ANNUAL_ARTICLE)
        self.assertEqual(old_annual.version, 1)
        self.assertEqual(old_annual.navigation_revision, 1)
        self.assertEqual(
            [edge.edge_id for edge in old_annual.edges],
            ["nav-annual-v1", "nav-release-v1"],
        )
        self.assertIn("旧稿", old_annual.body.text)
        self.assertEqual(current_annual.version, 2)
        self.assertEqual(current_annual.navigation_revision, 2)
        self.assertEqual(
            [edge.edge_id for edge in current_annual.edges],
            ["nav-annual-v2", "nav-release-v2"],
        )
        self.assertIn("新稿", current_annual.body.text)

        annual_history = archive.publication_history(ANNUAL_ARTICLE)
        self.assertGreaterEqual(len(annual_history), 2)
        self.assertEqual([publication.version for publication in annual_history], [1, 2])

    def test_reopen_at_independent_history_cursors_returns_accurate_pair(self) -> None:
        archive = build_demo_archive("late_deliveries")
        navigation_before_late = len(archive.navigation.records) - 1
        index_before_late = len(archive.body_index.records) - 1

        early = archive.reopen_at(
            ANNUAL_ARTICLE,
            version=1,
            navigation_seq=1,
            body_index_seq=1,
        )
        self.assertEqual(early.version, 1)
        self.assertEqual(early.navigation_revision, 1)
        self.assertEqual(early.edges[0].edge_id, "nav-annual-v1")
        self.assertIn("旧稿", early.body.text)

        replayed_new = archive.reopen_at(
            ANNUAL_ARTICLE,
            navigation_seq=navigation_before_late,
            body_index_seq=index_before_late,
        )
        self.assertEqual(replayed_new.version, 2)
        self.assertEqual(replayed_new.navigation_revision, 2)
        self.assertEqual(replayed_new.edges[0].edge_id, "nav-annual-v2")
        self.assertIn("新稿", replayed_new.body.text)

        self.assertIsNone(
            archive.navigation.snapshot_for_target(ANNUAL_ARTICLE, 2, seq=1)
        )
        self.assertEqual(
            archive.navigation.snapshot_for_target(ANNUAL_ARTICLE, 2, seq=2).revision,
            2,
        )

    def test_rendered_page_embeds_same_fragment_in_table_and_body_contexts(self) -> None:
        archive = build_demo_archive("economy_ready")
        page = archive.render_public_page(ANNUAL_ARTICLE)

        table_url = "https://news-archive.example/archive/table/annual-review/v2"
        body_url = "https://news-archive.example/archive/articles/annual-review/v2"
        self.assertIn('class="archive-table"', page)
        self.assertIn('class="archive-article"', page)
        self.assertIn("table-navigation-slot", page)
        self.assertIn("body-navigation-slot", page)
        self.assertIn(table_url, page)
        self.assertIn(body_url, page)

        tree = html5lib.parse(page)
        self.assertIsNotNone(tree)
        self.assertIn("新闻档案表格区", page)
        self.assertIn("年度回顾新稿（v2）", page)

    def test_batch_status_keeps_public_and_preview_separate(self) -> None:
        waiting = build_demo_archive("technology_ready")
        status = waiting.batch_status(DEMO_BATCH_ID)
        public_articles = {item.article for item in status["public"]}
        preview_articles = {item.article for item in status["preview"]}
        self.assertIn(RELEASE_ARTICLE, public_articles)
        self.assertIn(ANNUAL_ARTICLE, public_articles)
        self.assertEqual(preview_articles, {ANNUAL_ARTICLE})

        complete = build_demo_archive("late_deliveries")
        complete_status = complete.batch_status(DEMO_BATCH_ID)
        self.assertEqual(
            {item.article for item in complete_status["public"]},
            {ANNUAL_ARTICLE, RELEASE_ARTICLE},
        )
        self.assertEqual(complete_status["preview"], ())


class ExactBodyAndErrorTests(unittest.TestCase):
    def test_catalog_waits_for_exact_body_even_when_index_arrives(self) -> None:
        archive = NewsArchive()
        body_text = "confirmed body"
        entry = BodyIndexEntry(
            article="local-story",
            version=1,
            column="news",
            digest=digest_text(body_text),
            location="archive://local-story/v1.html",
            body=None,
        )
        archive.receive_body_index(BodyIndexDelivery(1, (entry,)))

        self.assertEqual(archive.public_catalog(), ())
        with self.assertRaises(UnknownArticleError):
            archive.open_article("local-story")

        archive.put_body(
            "local-story",
            1,
            body_text,
            digest=entry.digest,
            location=entry.location,
            column="news",
        )
        catalog = archive.public_catalog()
        self.assertEqual(len(catalog), 1)
        self.assertEqual(catalog[0].body.text, "confirmed body")

    def test_digest_mismatch_is_rejected(self) -> None:
        archive = NewsArchive()
        bad_entry = BodyIndexEntry(
            article="local-story",
            version=1,
            column="news",
            digest="sha256:does-not-match",
            location="archive://local/v1.html",
            body="actual body",
        )
        with self.assertRaises(DigestMismatchError):
            archive.receive_body_index(BodyIndexDelivery(1, (bad_entry,)))

        with self.assertRaises(DigestMismatchError):
            archive.put_body("local-story", 1, "different body", digest=digest_text("expected"))

    def test_unknown_version_cannot_be_reopened(self) -> None:
        archive = build_demo_archive("initial")
        with self.assertRaises(UnknownArticleError):
            archive.open_article(ANNUAL_ARTICLE, version=99)


if __name__ == "__main__":
    unittest.main()
