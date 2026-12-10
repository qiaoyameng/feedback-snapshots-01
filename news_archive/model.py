from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def digest_text(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


class NewsArchiveError(Exception):
    """Base class for news archive domain errors."""


class DigestMismatchError(NewsArchiveError):
    """Raised when an exact body does not match its index digest."""


class UnknownArticleError(NewsArchiveError):
    """Raised when a requested article has no published version."""


@dataclass(frozen=True)
class NavigationEdge:
    edge_id: str
    article: str
    version: int
    label: str
    href: str
    column: str = "general"
    context: str | None = None
    revision: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "edge_id": self.edge_id,
            "article": self.article,
            "version": self.version,
            "label": self.label,
            "href": self.href,
            "column": self.column,
            "context": self.context,
            "revision": self.revision,
        }


@dataclass(frozen=True)
class NavigationDelivery:
    revision: int
    edges: tuple[NavigationEdge, ...]
    batch_id: str | None = None
    channel: str = "navigation-exchange"

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "batch_id": self.batch_id,
            "channel": self.channel,
            "edges": [edge.to_dict() for edge in self.edges],
        }


@dataclass(frozen=True)
class BodyIndexEntry:
    article: str
    version: int
    column: str
    digest: str
    location: str
    batch_id: str | None = None
    body: str | None = None
    revision: int = 1

    @classmethod
    def create(
        cls,
        article: str,
        version: int,
        column: str,
        body: str,
        location: str,
        batch_id: str | None = None,
        revision: int = 1,
    ) -> "BodyIndexEntry":
        return cls(
            article=article,
            version=version,
            column=column,
            digest=digest_text(body),
            location=location,
            batch_id=batch_id,
            body=body,
            revision=revision,
        )

    def to_dict(self, include_body: bool = False) -> dict[str, Any]:
        result: dict[str, Any] = {
            "article": self.article,
            "version": self.version,
            "column": self.column,
            "digest": self.digest,
            "location": self.location,
            "batch_id": self.batch_id,
            "revision": self.revision,
        }
        if include_body:
            result["body"] = self.body
        return result


@dataclass(frozen=True)
class BodyIndexDelivery:
    revision: int
    entries: tuple[BodyIndexEntry, ...]
    batch_id: str | None = None
    channel: str = "body-index-exchange"

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "batch_id": self.batch_id,
            "channel": self.channel,
            "entries": [entry.to_dict() for entry in self.entries],
        }


@dataclass(frozen=True)
class BodyVersion:
    article: str
    version: int
    text: str
    digest: str
    location: str | None = None
    column: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "article": self.article,
            "version": self.version,
            "digest": self.digest,
            "location": self.location,
            "column": self.column,
        }


@dataclass(frozen=True)
class DeliveryRecord:
    seq: int
    channel: str
    arrived_at: datetime
    revision: int
    payload: Any
    applied: bool
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload = self.payload.to_dict() if hasattr(self.payload, "to_dict") else self.payload
        return {
            "seq": self.seq,
            "channel": self.channel,
            "arrived_at": self.arrived_at.isoformat(),
            "revision": self.revision,
            "applied": self.applied,
            "note": self.note,
            "payload": payload,
        }


def entries_by_article(entries: Mapping[str, BodyIndexEntry]) -> tuple[BodyIndexEntry, ...]:
    return tuple(sorted(entries.values(), key=lambda entry: (entry.column, entry.article)))
