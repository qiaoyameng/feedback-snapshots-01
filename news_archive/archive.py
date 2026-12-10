from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from .history import BodyIndexHistory, BodyStore, NavigationHistory
from .model import (
    BodyIndexDelivery,
    BodyVersion,
    NavigationDelivery,
    NavigationEdge,
    UnknownArticleError,
    utc_now,
)
from .rendering import (
    DEFAULT_BODY_CONTEXT,
    DEFAULT_TABLE_CONTEXT,
    NavigationContext,
    navigation_fragment_html,
    render_archive_page,
    render_navigation,
)


@dataclass(frozen=True)
class Publication:
    publication_id: str
    seq: int
    article: str
    column: str
    version: int
    digest: str
    location: str | None
    navigation_revision: int | None
    edges: tuple[NavigationEdge, ...]
    body: BodyVersion
    batch_id: str | None
    published_at: datetime

    def render_navigation(self, context: NavigationContext) -> str:
        fragment = navigation_fragment_html(self.edges)
        return render_navigation(fragment, context)

    def render_page(
        self,
        *,
        table_context: NavigationContext = DEFAULT_TABLE_CONTEXT,
        body_context: NavigationContext = DEFAULT_BODY_CONTEXT,
    ) -> str:
        return render_archive_page(
            self,
            table_context=table_context,
            body_context=body_context,
        )


PublishedArticle = Publication


@dataclass(frozen=True)
class PreviewEntry:
    edge_id: str
    article: str
    column: str
    version: int
    navigation_revision: int | None
    edges: tuple[NavigationEdge, ...]
    status: str
    reason: str
    batch_id: str | None


class NewsArchive:
    """Coordinates versioned navigation and exact body-index delivery channels."""

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] = utc_now,
        table_context: NavigationContext = DEFAULT_TABLE_CONTEXT,
        body_context: NavigationContext = DEFAULT_BODY_CONTEXT,
    ) -> None:
        self._clock = clock
        self.navigation_history = NavigationHistory(clock=clock)
        self.body_index_history = BodyIndexHistory(clock=clock)
        self.body_store = BodyStore()
        self._publication_log: list[Publication] = []
        self._current_publications: dict[str, Publication] = {}
        self._preview_entries: dict[str, PreviewEntry] = {}
        self._publication_seq = 0
        self.table_context = table_context
        self.body_context = body_context

    @property
    def navigation(self) -> NavigationHistory:
        return self.navigation_history

    @property
    def body_index(self) -> BodyIndexHistory:
        return self.body_index_history

    def receive_navigation(
        self,
        delivery: NavigationDelivery,
        *,
        arrived_at: datetime | None = None,
    ):
        record = self.navigation_history.receive(delivery, arrived_at=arrived_at)
        self.reconcile()
        return record

    def receive_body_index(
        self,
        delivery: BodyIndexDelivery,
        *,
        arrived_at: datetime | None = None,
    ):
        record = self.body_index_history.receive(delivery, arrived_at=arrived_at)
        for entry in delivery.entries:
            if entry.body is not None:
                self.body_store.put(
                    entry.article,
                    entry.version,
                    entry.body,
                    digest=entry.digest,
                    location=entry.location,
                    column=entry.column,
                )
        self.reconcile()
        return record

    def put_body(
        self,
        article: str,
        version: int,
        body_text: str,
        *,
        digest: str | None = None,
        location: str | None = None,
        column: str | None = None,
    ) -> BodyVersion:
        body = self.body_store.put(
            article,
            version,
            body_text,
            digest=digest,
            location=location,
            column=column,
        )
        self.reconcile()
        return body

    def reconcile(self) -> tuple[Publication, ...]:
        self._publish_ready_index_entries()
        self._rebuild_current_publications()
        self._rebuild_preview_entries()
        return tuple(self._publication_log)

    def _known_index_keys(self) -> list[tuple[str, int]]:
        keys: set[tuple[str, int]] = set()
        for record in self.body_index_history.records:
            for entry in record.payload.entries:
                keys.add((entry.article, entry.version))
        return sorted(keys)

    def _publish_ready_index_entries(self) -> None:
        for article, version in self._known_index_keys():
            entry = self.body_index_history.find_entry(article, version)
            if entry is None or not self.body_store.has_exact_index(entry):
                continue
            existing_binding = any(
                publication.article == article
                and publication.version == version
                and publication.navigation_revision == self._matching_nav_revision(article, version)
                for publication in self._publication_log
            )
            if existing_binding:
                continue

            body = self.body_store.require(article, version)
            nav_state = self.navigation_history.snapshot_for_target(article, version)
            if nav_state is None:
                edges: tuple[NavigationEdge, ...] = ()
                navigation_revision = None
            else:
                edges = tuple(nav_state.edges)
                navigation_revision = nav_state.revision

            self._publication_seq += 1
            publication = Publication(
                publication_id=f"publication-{self._publication_seq:06d}",
                seq=self._publication_seq,
                article=article,
                column=entry.column,
                version=version,
                digest=entry.digest,
                location=entry.location,
                navigation_revision=navigation_revision,
                edges=edges,
                body=body,
                batch_id=entry.batch_id,
                published_at=self._clock(),
            )
            self._publication_log.append(publication)

    def _matching_nav_revision(self, article: str, version: int) -> int | None:
        nav_state = self.navigation_history.snapshot_for_target(article, version)
        return None if nav_state is None else nav_state.revision

    def _rebuild_current_publications(self) -> None:
        current: dict[str, Publication] = {}
        for publication in self._publication_log:
            previous = current.get(publication.article)
            rank = (publication.version, publication.seq)
            if previous is None or rank > (previous.version, previous.seq):
                current[publication.article] = publication
        self._current_publications = current

    def _rebuild_preview_entries(self) -> None:
        previews: dict[str, PreviewEntry] = {}
        current_navigation = self.navigation_history.current
        batch_id = None
        if current_navigation.record is not None:
            batch_id = current_navigation.record.payload.batch_id

        for edge in current_navigation.edges:
            index_entry = self.body_index_history.find_entry(edge.article, edge.version)
            if index_entry is not None and self.body_store.has_exact_index(index_entry):
                continue

            if index_entry is None:
                status = "waiting_for_body_index"
                reason = (
                    f"navigation r{edge.revision} points to {edge.article} "
                    f"v{edge.version}, but no body index record exists"
                )
            else:
                status = "waiting_for_exact_body"
                reason = (
                    f"body index for {edge.article} v{edge.version} is present "
                    "but the exact body digest is not available"
                )

            previews[edge.edge_id] = PreviewEntry(
                edge_id=edge.edge_id,
                article=edge.article,
                column=edge.column,
                version=edge.version,
                navigation_revision=current_navigation.revision,
                edges=tuple(current_navigation.edges),
                status=status,
                reason=reason,
                batch_id=batch_id,
            )
        self._preview_entries = previews

    def public_catalog(self, column: str | None = None) -> tuple[Publication, ...]:
        publications = tuple(self._current_publications.values())
        if column is not None:
            publications = tuple(item for item in publications if item.column == column)
        return tuple(sorted(publications, key=lambda item: (item.column, item.article)))

    def preview_catalog(self, column: str | None = None) -> tuple[PreviewEntry, ...]:
        entries = tuple(self._preview_entries.values())
        if column is not None:
            entries = tuple(item for item in entries if item.column == column)
        return tuple(
            sorted(entries, key=lambda item: (item.column, item.article, item.version, item.edge_id))
        )

    def open_article(self, article: str, version: int | None = None) -> Publication:
        if version is None:
            publication = self._current_publications.get(article)
            if publication is None:
                raise UnknownArticleError(f"no public version for article {article!r}")
            return publication

        candidates = [
            publication
            for publication in self._publication_log
            if publication.article == article and publication.version == version
        ]
        if not candidates:
            raise UnknownArticleError(f"no published {article!r} version {version}")
        return max(candidates, key=lambda publication: publication.seq)

    def reopen_at(
        self,
        article: str,
        version: int | None = None,
        *,
        navigation_seq: int | None = None,
        body_index_seq: int | None = None,
    ) -> Publication:
        index_state = self.body_index_history.state_at(body_index_seq)
        if version is None:
            entry = index_state.entry_for(article)
        else:
            entry = index_state.entry_for_version(article, version)
        if entry is None:
            raise UnknownArticleError(
                f"no body index for {article!r} at index sequence {body_index_seq}"
            )

        body = self.body_store.get(entry.article, entry.version)
        if body is None or body.digest != entry.digest:
            raise UnknownArticleError(
                f"exact body for {article} v{entry.version} is unavailable at the replay point"
            )

        navigation_state = self.navigation_history.snapshot_for_target(
            article,
            entry.version,
            seq=navigation_seq,
        )
        if navigation_state is None:
            edges: tuple[NavigationEdge, ...] = ()
            navigation_revision = None
        else:
            edges = tuple(navigation_state.edges)
            navigation_revision = navigation_state.revision

        return Publication(
            publication_id=(
                f"replay-{article}-v{entry.version}-"
                f"nav{navigation_seq if navigation_seq is not None else 'latest'}-"
                f"index{body_index_seq if body_index_seq is not None else 'latest'}"
            ),
            seq=0,
            article=article,
            column=entry.column,
            version=entry.version,
            digest=entry.digest,
            location=entry.location,
            navigation_revision=navigation_revision,
            edges=edges,
            body=body,
            batch_id=entry.batch_id,
            published_at=self._clock(),
        )

    def publication_history(self, article: str | None = None) -> tuple[Publication, ...]:
        publications = self._publication_log
        if article is not None:
            publications = tuple(item for item in publications if item.article == article)
        return tuple(publications)

    def batch_status(self, batch_id: str) -> dict[str, tuple[Publication, ...] | tuple[PreviewEntry, ...]]:
        public = tuple(
            publication
            for publication in self._current_publications.values()
            if publication.batch_id == batch_id
        )
        preview = tuple(entry for entry in self._preview_entries.values() if entry.batch_id == batch_id)
        return {
            "public": tuple(sorted(public, key=lambda item: (item.column, item.article))),
            "preview": tuple(sorted(preview, key=lambda item: (item.column, item.article, item.version))),
        }

    def render_public_page(
        self,
        article: str,
        *,
        version: int | None = None,
        table_context: NavigationContext = DEFAULT_TABLE_CONTEXT,
        body_context: NavigationContext = DEFAULT_BODY_CONTEXT,
    ) -> str:
        publication = self.open_article(article, version)
        return publication.render_page(
            table_context=table_context,
            body_context=body_context,
        )
