from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .archive import NewsArchive
from .model import (
    BodyIndexDelivery,
    BodyIndexEntry,
    NavigationDelivery,
    NavigationEdge,
)
from .rendering import DEFAULT_TABLE_CONTEXT

DEMO_BATCH_ID = "B-20261211-63043"
ANNUAL_ARTICLE = "annual-review"
RELEASE_ARTICLE = "release-notes"
ECONOMY_COLUMN = "economy"
TECHNOLOGY_COLUMN = "technology"

OLD_ANNUAL_BODY = "年度回顾旧稿（v1）\n\n这是同名稿件的旧正文。新版导航到达但新版正文索引缺失时，公众目录仍打开此版本。"
NEW_ANNUAL_BODY = "年度回顾新稿（v2）\n\n这是同名稿件的新正文，等待与新版导航和确切索引齐备后公开。"
OLD_RELEASE_BODY = "发布说明旧稿（v1）\n\n同批技术栏目的旧版确认正文。"
NEW_RELEASE_BODY = "发布说明新稿（v2）\n\n同批技术栏目已确认的新正文，不应被等待中的经济栏目阻塞。"

STAGES = (
    "initial",
    "nav_arrived",
    "technology_ready",
    "economy_ready",
    "late_deliveries",
)


def demo_time(minutes: int) -> datetime:
    return datetime(2026, 12, 11, 1, 0, tzinfo=timezone.utc) + timedelta(minutes=minutes)


def old_navigation_delivery() -> NavigationDelivery:
    edges = (
        NavigationEdge(
            edge_id="nav-annual-v1",
            article=ANNUAL_ARTICLE,
            version=1,
            label="年度回顾 · 旧版",
            href="annual-review/v1",
            column=ECONOMY_COLUMN,
            revision=1,
        ),
        NavigationEdge(
            edge_id="nav-release-v1",
            article=RELEASE_ARTICLE,
            version=1,
            label="发布说明 · 旧版",
            href="release-notes/v1",
            column=TECHNOLOGY_COLUMN,
            revision=1,
        ),
    )
    return NavigationDelivery(revision=1, edges=edges, batch_id=DEMO_BATCH_ID)


def new_navigation_delivery() -> NavigationDelivery:
    edges = (
        NavigationEdge(
            edge_id="nav-annual-v2",
            article=ANNUAL_ARTICLE,
            version=2,
            label="年度回顾 · 新版（预览）",
            href="annual-review/v2",
            column=ECONOMY_COLUMN,
            revision=2,
        ),
        NavigationEdge(
            edge_id="nav-release-v2",
            article=RELEASE_ARTICLE,
            version=2,
            label="发布说明 · 新版",
            href="release-notes/v2",
            column=TECHNOLOGY_COLUMN,
            revision=2,
        ),
    )
    return NavigationDelivery(revision=2, edges=edges, batch_id=DEMO_BATCH_ID)


def old_index_delivery() -> BodyIndexDelivery:
    entries = (
        BodyIndexEntry.create(
            ANNUAL_ARTICLE,
            1,
            ECONOMY_COLUMN,
            OLD_ANNUAL_BODY,
            f"archive://{ANNUAL_ARTICLE}/v1.html",
            batch_id=DEMO_BATCH_ID,
            revision=1,
        ),
        BodyIndexEntry.create(
            RELEASE_ARTICLE,
            1,
            TECHNOLOGY_COLUMN,
            OLD_RELEASE_BODY,
            f"archive://{RELEASE_ARTICLE}/v1.html",
            batch_id=DEMO_BATCH_ID,
            revision=1,
        ),
    )
    return BodyIndexDelivery(revision=1, entries=entries, batch_id=DEMO_BATCH_ID)


def technology_index_delivery() -> BodyIndexDelivery:
    entry = BodyIndexEntry.create(
        RELEASE_ARTICLE,
        2,
        TECHNOLOGY_COLUMN,
        NEW_RELEASE_BODY,
        f"archive://{RELEASE_ARTICLE}/v2.html",
        batch_id=DEMO_BATCH_ID,
        revision=2,
    )
    return BodyIndexDelivery(revision=2, entries=(entry,), batch_id=DEMO_BATCH_ID)


def economy_index_delivery() -> BodyIndexDelivery:
    entry = BodyIndexEntry.create(
        ANNUAL_ARTICLE,
        2,
        ECONOMY_COLUMN,
        NEW_ANNUAL_BODY,
        f"archive://{ANNUAL_ARTICLE}/v2.html",
        batch_id=DEMO_BATCH_ID,
        revision=3,
    )
    return BodyIndexDelivery(revision=3, entries=(entry,), batch_id=DEMO_BATCH_ID)


def build_demo_archive(stage: str = "late_deliveries") -> NewsArchive:
    if stage not in STAGES:
        raise ValueError(f"unknown demo stage {stage!r}; expected one of {STAGES}")

    timestamps = iter(demo_time(minute) for minute in range(10))
    archive = NewsArchive(clock=lambda: next(timestamps))

    archive.receive_navigation(old_navigation_delivery(), arrived_at=demo_time(0))
    archive.receive_body_index(old_index_delivery(), arrived_at=demo_time(1))
    if stage == "initial":
        return archive

    archive.receive_navigation(new_navigation_delivery(), arrived_at=demo_time(2))
    if stage == "nav_arrived":
        return archive

    archive.receive_body_index(technology_index_delivery(), arrived_at=demo_time(3))
    if stage == "technology_ready":
        return archive

    archive.receive_body_index(economy_index_delivery(), arrived_at=demo_time(4))
    if stage == "economy_ready":
        return archive

    archive.receive_navigation(
        NavigationDelivery(revision=1, edges=old_navigation_delivery().edges),
        arrived_at=demo_time(5),
    )
    archive.receive_body_index(
        BodyIndexDelivery(revision=1, entries=old_index_delivery().entries),
        arrived_at=demo_time(6),
    )
    return archive


def main() -> None:
    archive = build_demo_archive()
    print("Public catalog:")
    for publication in archive.public_catalog():
        print(
            f"  [{publication.column}] {publication.article} v{publication.version} "
            f"nav=r{publication.navigation_revision} {publication.digest[:19]}..."
        )

    print("\nPreview catalog:")
    for entry in archive.preview_catalog():
        print(f"  [{entry.column}] {entry.article} v{entry.version} {entry.status}: {entry.reason}")

    old_annual = archive.open_article(ANNUAL_ARTICLE, version=1)
    new_annual = archive.open_article(ANNUAL_ARTICLE)
    print("\nHistorical reopen:")
    print(f"  old annual body starts: {old_annual.body.text.splitlines()[0]}")
    print(f"  old annual navigation revision: {old_annual.navigation_revision}")
    print(f"  current annual version: v{new_annual.version}")
    print(f"  current annual navigation revision: {new_annual.navigation_revision}")

    page = new_annual.render_page()
    table_link = new_annual.render_navigation(DEFAULT_TABLE_CONTEXT)
    print("\nRendered page bytes:", len(page))
    print("Table navigation contains resolved URL:", "https://news-archive.example/archive/table/annual-review/v2" in table_link)
    print("Late navigation records applied:", [record.applied for record in archive.navigation.records[-2:]])


if __name__ == "__main__":
    main()
