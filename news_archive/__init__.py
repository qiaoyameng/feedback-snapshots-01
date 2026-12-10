"""Versioned news archive with independent navigation and index delivery histories."""

from .archive import NewsArchive, PublishedArticle, PreviewEntry, Publication
from .history import (
    BodyIndexHistory,
    BodyIndexState,
    DeliveryRecord,
    NavigationHistory,
    NavigationState,
)
from .model import (
    BodyIndexDelivery,
    BodyIndexEntry,
    BodyVersion,
    DigestMismatchError,
    NavigationDelivery,
    NavigationEdge,
    NewsArchiveError,
    UnknownArticleError,
    digest_text,
)
from .rendering import (
    BODY_CONTEXT,
    TABLE_CONTEXT,
    NavigationContext,
    navigation_fragment_html,
    render_archive_page,
    render_navigation,
)

__all__ = [
    "BODY_CONTEXT",
    "TABLE_CONTEXT",
    "BodyIndexDelivery",
    "BodyIndexEntry",
    "BodyIndexHistory",
    "BodyIndexState",
    "BodyVersion",
    "DeliveryRecord",
    "DigestMismatchError",
    "NavigationContext",
    "NavigationDelivery",
    "NavigationEdge",
    "NavigationHistory",
    "NavigationState",
    "NewsArchive",
    "NewsArchiveError",
    "PreviewEntry",
    "Publication",
    "PublishedArticle",
    "UnknownArticleError",
    "digest_text",
    "navigation_fragment_html",
    "render_archive_page",
    "render_navigation",
]

__version__ = "1.0.0"
