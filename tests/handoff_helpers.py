"""Replay helpers for the local column handoff tests."""

from __future__ import annotations

import feedparser
from feedparser.handoff import ColumnHandoff, Edition

HANDOFF_NS = "https://example.org/ns/column-handoff"


def workspace_feed(
    column: str,
    issue: str,
    page: int,
    revision: int,
    *,
    title: str | None = None,
    signed: str | None = "desk-a",
    entries=(),
    withdraw=(),
    next_href: str | None = None,
    self_href: str | None = None,
    replaces: int | None = None,
) -> str:
    """Build an Atom feed with a handoff page declaration."""

    title_xml = f"<title>{title}</title>" if title else ""
    self_href = self_href or f"https://example.test/{column}/{issue}/{page}"
    next_xml = f'<link rel="next" href="{next_href}"/>' if next_href else ""
    signed_xml = f"<fh:signed>{signed}</fh:signed>" if signed else ""
    replaces_xml = f"<fh:replaces>{replaces}</fh:replaces>" if replaces else ""
    withdraw_xml = "".join(
        f'<fh:withdraw ref="{entry_id}"/>' for entry_id in withdraw
    )
    entry_xml = "".join(_entry_xml(entry) for entry in entries)
    return (
        f'<feed xmlns="http://www.w3.org/2005/Atom" xmlns:fh="{HANDOFF_NS}">'
        f"<id>tag:example.test,2026:{column}:{issue}:{page}:{revision}</id>"
        f"{title_xml}"
        f'<link rel="self" href="{self_href}"/>'
        f"{next_xml}"
        f"<fh:column>{column}</fh:column>"
        f"<fh:issue>{issue}</fh:issue>"
        f"<fh:page>{page}</fh:page>"
        f"<fh:revision>{revision}</fh:revision>"
        f"{signed_xml}{replaces_xml}{withdraw_xml}"
        f"{entry_xml}"
        f"</feed>"
    )


def _entry_xml(entry) -> str:
    entry_id, title, link, source_id, source_title, source_link = entry
    title_xml = f"<title>{title}</title>" if title else ""
    link_xml = f'<link rel="alternate" href="{link}"/>' if link else ""
    source_xml = ""
    if source_id or source_title or source_link:
        source_xml = "<source>"
        if source_id:
            source_xml += f"<id>{source_id}</id>"
        if source_title:
            source_xml += f"<title>{source_title}</title>"
        if source_link:
            source_xml += f'<link rel="alternate" href="{source_link}"/>'
        source_xml += "</source>"
    return f"<entry><id>{entry_id}</id>{title_xml}{link_xml}{source_xml}</entry>"


def parse(feed_text: str):
    return feedparser.parse(feed_text)


def replay(pages):
    handoff = ColumnHandoff()
    for text in pages:
        handoff.ingest(parse(text))
    return handoff


def summarize(edition: Edition | None) -> dict:
    if edition is None:
        return {}
    return {
        "title": edition.title,
        "entries": [
            (
                entry.id,
                entry.title,
                entry.page,
                entry.source.title if entry.source else None,
            )
            for entry in edition.entries
        ],
        "sources": [source.title for source in edition.sources],
        "pages": list(edition.pages),
        "published": edition.published,
        "complete": edition.complete,
        "diagnostics": [item.code for item in edition.diagnostics],
        "sequence": edition.sequence,
        "historical": edition.historical,
    }


A = (
    "e-a",
    "A",
    "https://example.test/entry/a",
    "w-one",
    "Wire One",
    "https://wire.test/one",
)
B = (
    "e-b",
    "B",
    "https://example.test/entry/b",
    "w-two",
    "Wire Two",
    "https://wire.test/two",
)
C = (
    "e-c",
    "C",
    "https://example.test/entry/c",
    "w-three",
    "Wire Three",
    "https://wire.test/three",
)
