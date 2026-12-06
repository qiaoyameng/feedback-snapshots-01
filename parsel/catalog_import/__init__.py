"""Local catalog import built on actual Parsel node selection.

The supplier's old catalog identifies a variant by supplier, article number,
variant and its position in that edition. The batch catalog gives the official
number. A reconciliation page is the only bridge between the two, and it is
usable only when every field of the bridge can be re-read from its original
page as a concrete Parsel node.

A description that happens to be equal, or a row that happens to sit at the
same position, is never evidence by itself. The row is always selected by its
variant and article attributes, and the claim is verified against the stored
source pages before any join.

The ledger is append-only. Withdrawals append a revision that supersedes the
earlier join, they never delete it. ``report_old`` can therefore be evaluated
at any revision cutoff and reproduce the attribution that was in force before a
withdrawal. Duplicate catalog rows and duplicate reconciliations are accepted
as repeated evidence without duplicating a join, and all earlier warehouse-row
history stays available.

If two signatures of the same order send different variants to one official
number, only that official group is held for review. Other complete article
groups in the same batch may still publish.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, NamedTuple

from parsel import Selector

if TYPE_CHECKING:
    from parsel.selector import Selector as SelectorType


class CatalogImportError(ValueError):
    """A catalog page or reconciliation page cannot be read as claimed."""


class ReconciliationRejected(CatalogImportError):
    """A reconciliation claim is incomplete, unverified, or unsafe to apply."""

    def __init__(self, reason: str, *, claim: str | None = None) -> None:
        self.reason = reason
        self.claim = claim
        super().__init__(f"{claim or 'reconciliation'}: {reason}")


class DuplicateClaim(CatalogImportError):
    """The same reconciliation step has already been applied."""

    def __init__(self, claim: str) -> None:
        self.claim = claim
        super().__init__(f"{claim}: duplicate delivery; already applied")


class SameOrderConflict(ReconciliationRejected):
    """Two signatures of the same order send different variants to one number."""

    def __init__(self, reason: str, *, group: str) -> None:
        self.group = group
        super().__init__(reason, claim=group)


LocationKey = tuple[str, str, str, str]
BatchKey = tuple[str, str, str, str]


def _xpath_literal(value: str) -> str:
    """Quote *value* safely for an XPath expression."""
    if "'" not in value:
        return f"'{value}'"
    if '"' not in value:
        return f'"{value}"'
    parts = value.split("'")
    return "concat(" + ', "\'", '.join(f"'{part}'" for part in parts) + ")"


def _string(node: SelectorType, expression: str, where: str) -> str:
    value = node.xpath(f"string({expression})").get()
    if value is None or str(value) == "":
        raise CatalogImportError(f"{where}: missing or empty {expression}")
    return str(value)


def _integer(node: SelectorType, expression: str, where: str) -> int:
    value = _string(node, expression, where)
    try:
        return int(value)
    except ValueError as error:
        raise CatalogImportError(
            f"{where}: {expression} is not an integer: {value!r}"
        ) from error


@dataclass(frozen=True)
class Location:
    """A provisional location in an old edition."""

    edition: str
    supplier: str
    article: str
    variant: str
    position: int
    description: str

    @property
    def key(self) -> LocationKey:
        return (self.edition, self.supplier, self.article, self.variant)


@dataclass(frozen=True)
class BatchLocation:
    """An official location in a batch edition."""

    edition: str
    supplier: str
    article: str
    variant: str
    position: int
    description: str

    @property
    def key(self) -> BatchKey:
        return (self.edition, self.supplier, self.article, self.variant)


@dataclass(frozen=True)
class CatalogRow:
    """An old-edition row read through one concrete Parsel node."""

    location: Location
    page_id: str
    node_path: str
    locator: str


@dataclass(frozen=True)
class BatchRow:
    """A batch-edition row read through one concrete Parsel node."""

    location: BatchLocation
    page_id: str
    node_path: str
    locator: str


@dataclass(frozen=True)
class ReconciliationClaim:
    """One signed step in a supplier reconciliation.

    ``signature`` is the signing order written on the page. It is not inferred
    from row display order. Both sides of the claim carry explicit variant and
    position values; a description is only checked for equality after the row
    has already been identified by its variant.
    """

    claim_id: str
    old_location: Location
    official: str
    batch_location: BatchLocation
    signature: int
    action: str
    source_page: str
    source_path: str

    @property
    def group(self) -> tuple[str, str]:
        return (self.batch_location.edition, self.official)

    def payload(self) -> tuple[object, ...]:
        """The verified content of the claim, excluding its page location."""
        return (
            self.claim_id,
            self.action,
            self.signature,
            self.old_location.edition,
            self.old_location.supplier,
            self.old_location.article,
            self.old_location.variant,
            self.old_location.position,
            self.old_location.description,
            self.official,
            self.batch_location.edition,
            self.batch_location.variant,
            self.batch_location.position,
            self.batch_location.description,
        )

    @property
    def digest(self) -> str:
        encoded = json.dumps(self.payload(), ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ReconciliationPage:
    """A whole reconciliation delivery and its verified claim digest."""

    page_id: str
    claims: tuple[ReconciliationClaim, ...]

    @property
    def digest(self) -> str:
        payload = [claim.payload() for claim in self.claims]
        encoded = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        )
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Revision:
    """One immutable entry in the import ledger."""

    revision: int
    claim_id: str
    action: str
    signature: int
    old_location: Location
    official: str
    batch_location: BatchLocation
    supersedes: int | None
    old_source: CatalogRow
    batch_source: BatchRow
    claim_source: dict[str, str]
    supplement_sources: list[tuple[str, str]] = field(default_factory=list)

    @property
    def evidence(self) -> dict[str, object]:
        return {
            "old_page": self.old_source.page_id,
            "old_path": self.old_source.node_path,
            "batch_page": self.batch_source.page_id,
            "batch_path": self.batch_source.node_path,
            "claim_page": self.claim_source["page"],
            "claim_path": self.claim_source["path"],
            "supplements": [
                {"page": page_id, "path": path}
                for page_id, path in self.supplement_sources
            ],
        }


class Verification(NamedTuple):
    """The original nodes that were re-read to accept one claim."""

    old_row: CatalogRow
    batch_row: BatchRow


@dataclass
class HeldGroup:
    """An official group left pending because signatures disagree."""

    group: tuple[str, str]
    reason: str
    claims: list[ReconciliationClaim] = field(default_factory=list)


@dataclass
class RejectedClaim:
    """A claim that could not be used yet."""

    claim: ReconciliationClaim
    reason: str


@dataclass
class ImportResult:
    """Outcome of one reconciliation delivery."""

    page_id: str
    applied: list[Revision] = field(default_factory=list)
    duplicates: list[ReconciliationClaim] = field(default_factory=list)
    held: list[HeldGroup] = field(default_factory=list)
    rejected: list[RejectedClaim] = field(default_factory=list)

    @property
    def duplicate_page(self) -> bool:
        return not self.applied and not self.rejected and bool(self.duplicates)


def _old_row_from_node(node: SelectorType, page_id: str) -> CatalogRow:
    edition = _string(
        node,
        "ancestor::section[@data-role='old-catalog']/@data-edition",
        page_id,
    )
    supplier = _string(
        node,
        "ancestor::section[@data-role='old-catalog']/@data-supplier",
        page_id,
    )
    article = _string(node, "@data-article", page_id)
    variant = _string(node, "@data-variant", page_id)
    position = _integer(node, "@data-position", page_id)
    description = _string(
        node, "normalize-space(.//p[@class='description']/text())", page_id
    )
    locator = (
        "//section[@data-role='old-catalog' and "
        f"@data-edition={_xpath_literal(edition)} and "
        f"@data-supplier={_xpath_literal(supplier)}]"
        "//article[@data-kind='variant' and "
        f"@data-article={_xpath_literal(article)} and "
        f"@data-variant={_xpath_literal(variant)}]"
    )
    return CatalogRow(
        location=Location(edition, supplier, article, variant, position, description),
        page_id=page_id,
        node_path=locator,
        locator=locator,
    )


def _batch_row_from_node(node: SelectorType, page_id: str) -> BatchRow:
    edition = _string(
        node,
        "ancestor::section[@data-role='batch-catalog']/@data-edition",
        page_id,
    )
    supplier = _string(
        node,
        "ancestor::section[@data-role='batch-catalog']/@data-supplier",
        page_id,
    )
    article = _string(node, "@data-official", page_id)
    variant = _string(node, "@data-variant", page_id)
    position = _integer(node, "@data-position", page_id)
    description = _string(
        node, "normalize-space(.//p[@class='description']/text())", page_id
    )
    locator = (
        "//section[@data-role='batch-catalog' and "
        f"@data-edition={_xpath_literal(edition)} and "
        f"@data-supplier={_xpath_literal(supplier)}]"
        "//article[@data-kind='batch-variant' and "
        f"@data-official={_xpath_literal(article)} and "
        f"@data-variant={_xpath_literal(variant)}]"
    )
    return BatchRow(
        location=BatchLocation(
            edition, supplier, article, variant, position, description
        ),
        page_id=page_id,
        node_path=locator,
        locator=locator,
    )


def read_old_catalog(text: str, page_id: str = "old") -> list[CatalogRow]:
    """Read all variant rows of one old-edition catalog page."""
    selector = Selector(text=text, base_url=page_id)
    return [
        _old_row_from_node(node, page_id)
        for node in selector.xpath(
            "//section[@data-role='old-catalog']//article[@data-kind='variant']"
        )
    ]


def read_batch_catalog(text: str, page_id: str = "batch") -> list[BatchRow]:
    """Read all variant rows of one batch catalog page."""
    selector = Selector(text=text, base_url=page_id)
    return [
        _batch_row_from_node(node, page_id)
        for node in selector.xpath(
            "//section[@data-role='batch-catalog']//article[@data-kind='batch-variant']"
        )
    ]


def _claim_from_node(node: SelectorType, page_id: str) -> ReconciliationClaim:
    claim_id = _string(node, "@data-claim-id", page_id)
    action = _string(node, "@data-action", page_id)
    if action not in {"accept", "withdraw"}:
        raise ReconciliationRejected(f"unknown action {action!r}", claim=claim_id)
    signature = _integer(node, "@data-signature", page_id)
    old_edition = _string(node, ".//span[@class='old-edition']/text()", page_id)
    old_supplier = _string(node, ".//span[@class='old-supplier']/text()", page_id)
    old_article = _string(node, ".//span[@class='old-article']/text()", page_id)
    old_variant = _string(node, ".//span[@class='old-variant']/text()", page_id)
    old_position = _integer(node, ".//span[@class='old-position']/text()", page_id)
    old_description = _string(
        node, "normalize-space(.//p[@class='description']/text())", page_id
    )
    batch_edition = _string(node, ".//span[@class='batch-edition']/text()", page_id)
    official = _string(node, ".//span[@class='official-number']/text()", page_id)
    batch_variant = _string(node, ".//span[@class='batch-variant']/text()", page_id)
    batch_position = _integer(node, ".//span[@class='batch-position']/text()", page_id)
    batch_description = _string(
        node, "normalize-space(.//p[@class='batch-description']/text())", page_id
    )
    source_path = (
        "/section[@data-role='reconciliation']"
        "//div[@data-kind='acknowledgment' and "
        f"@data-claim-id={_xpath_literal(claim_id)}]"
    )
    return ReconciliationClaim(
        claim_id=claim_id,
        old_location=Location(
            edition=old_edition,
            supplier=old_supplier,
            article=old_article,
            variant=old_variant,
            position=old_position,
            description=old_description,
        ),
        official=official,
        batch_location=BatchLocation(
            edition=batch_edition,
            supplier=old_supplier,
            article=official,
            variant=batch_variant,
            position=batch_position,
            description=batch_description,
        ),
        signature=signature,
        action=action,
        source_page=page_id,
        source_path=source_path,
    )


def read_reconciliation(
    text: str, page_id: str = "reconciliation"
) -> ReconciliationPage:
    """Read a reconciliation page into claims without joining anything."""
    selector = Selector(text=text, base_url=page_id)
    claims = [
        _claim_from_node(node, page_id)
        for node in selector.xpath(
            "//section[@data-role='reconciliation']//div[@data-kind='acknowledgment']"
        )
    ]
    seen: set[str] = set()
    for claim in claims:
        if claim.claim_id in seen:
            raise ReconciliationRejected(
                "duplicate claim identity inside one page", claim=claim.claim_id
            )
        seen.add(claim.claim_id)
    return ReconciliationPage(page_id=page_id, claims=tuple(claims))


class CatalogImport:
    """An append-only local import ledger over verified Parsel nodes."""

    def __init__(self) -> None:
        self._old_rows: dict[LocationKey, CatalogRow] = {}
        self._old_sources: dict[LocationKey, list[CatalogRow]] = {}
        self._batch_rows: dict[BatchKey, BatchRow] = {}
        self._batch_sources: dict[BatchKey, list[BatchRow]] = {}
        self._old_pages: dict[str, Selector] = {}
        self._batch_pages: dict[str, Selector] = {}
        self._reconciliation_pages: dict[str, Selector] = {}
        self._reconciliation_text: dict[str, str] = {}
        self._revisions: list[Revision] = []
        self._active_by_old: dict[LocationKey, int] = {}
        self._active_by_batch: dict[BatchKey, int] = {}
        self._applied_claims: set[str] = set()
        self._received_claims: dict[str, str] = {}
        self._held_groups: dict[tuple[str, str], HeldGroup] = {}

    @property
    def revisions(self) -> tuple[Revision, ...]:
        return tuple(self._revisions)

    @property
    def held_groups(self) -> tuple[HeldGroup, ...]:
        return tuple(self._held_groups.values())

    def load_old(self, page_id: str, text: str) -> list[CatalogRow]:
        """Read an old-edition page and keep every delivered row source."""
        selector = Selector(text=text, base_url=page_id)
        rows = [
            _old_row_from_node(node, page_id)
            for node in selector.xpath(
                "//section[@data-role='old-catalog']//article[@data-kind='variant']"
            )
        ]
        self._old_pages[page_id] = selector
        for row in rows:
            key = row.location.key
            existing = self._old_rows.get(key)
            if existing is None:
                self._old_rows[key] = row
                self._old_sources[key] = [row]
                continue
            if (
                existing.location.position != row.location.position
                or existing.location.description != row.location.description
            ):
                raise CatalogImportError(
                    f"{page_id}: conflicting duplicate of {key}: "
                    f"{existing.node_path} vs {row.node_path}"
                )
            self._old_sources[key].append(row)
        return rows

    def load_batch(self, page_id: str, text: str) -> list[BatchRow]:
        """Read a batch-catalog page and keep every delivered row source."""
        selector = Selector(text=text, base_url=page_id)
        rows = [
            _batch_row_from_node(node, page_id)
            for node in selector.xpath(
                "//section[@data-role='batch-catalog']"
                "//article[@data-kind='batch-variant']"
            )
        ]
        self._batch_pages[page_id] = selector
        for row in rows:
            key = row.location.key
            existing = self._batch_rows.get(key)
            if existing is None:
                self._batch_rows[key] = row
                self._batch_sources[key] = [row]
                continue
            if (
                existing.location.position != row.location.position
                or existing.location.description != row.location.description
            ):
                raise CatalogImportError(
                    f"{page_id}: conflicting duplicate of {key}: "
                    f"{existing.node_path} vs {row.node_path}"
                )
            self._batch_sources[key].append(row)
        return rows

    def load_reconciliation(self, page_id: str, text: str) -> ReconciliationPage:
        """Read a reconciliation page and record this delivery of its claims.

        A claim's identity is its verified content, not the page id it arrived
        on. Re-delivering the same step under another page id is recorded as a
        replay, so it cannot create a second join.
        """
        existing = self._reconciliation_text.get(page_id)
        if existing is not None and existing != text:
            raise ReconciliationRejected(
                f"{page_id}: two different reconciliation pages were delivered "
                "under one page id"
            )
        page = read_reconciliation(text, page_id=page_id)
        self._reconciliation_pages[page_id] = Selector(text=text, base_url=page_id)
        self._reconciliation_text[page_id] = text
        for claim in page.claims:
            self._received_claims.setdefault(claim.digest, page_id)
        return page

    def old_rows(self, edition: str) -> list[CatalogRow]:
        return [
            row for row in self._old_rows.values() if row.location.edition == edition
        ]

    def old_sources(self, location: LocationKey) -> list[CatalogRow]:
        """Every delivered source for one old row, including supplements."""
        return list(self._old_sources.get(location, ()))

    def batch_rows(self, edition: str) -> list[BatchRow]:
        return [
            row for row in self._batch_rows.values() if row.location.edition == edition
        ]

    def import_page(self, page: ReconciliationPage) -> ImportResult:
        """Verify and apply one whole reconciliation delivery.

        Claims whose original nodes cannot be resolved are left pending rather
        than guessed. A duplicate delivery contributes no new revision. Groups
        with conflicting same-order signatures are held without blocking
        unrelated complete groups.
        """
        if page.page_id not in self._reconciliation_pages:
            raise ReconciliationRejected(
                f"{page.page_id}: load this reconciliation with load_reconciliation "
                "before importing it"
            )
        result = ImportResult(page_id=page.page_id)

        if (
            all(claim.digest in self._applied_claims for claim in page.claims)
            and page.claims
        ):
            result.duplicates.extend(page.claims)
            return result

        held_by_group: dict[tuple[str, str], HeldGroup] = {}
        for claim in page.claims:
            if claim.action != "accept":
                continue
            group = claim.group
            held = held_by_group.setdefault(group, HeldGroup(group=group, reason=""))
            held.claims.append(claim)
        for group, held in held_by_group.items():
            if self._group_signatures_conflict(held.claims):
                held.reason = (
                    f"signatures of the same order send different variants to "
                    f"official {group[1]!r}; only this group is held"
                )
                self._held_groups[group] = held
                result.held.append(held)
            else:
                self._held_groups.pop(group, None)

        for claim in sorted(
            page.claims, key=lambda item: (item.signature, item.claim_id)
        ):
            group = claim.group
            if group in self._held_groups:
                continue
            if claim.digest in self._applied_claims:
                result.duplicates.append(claim)
                continue
            try:
                revision = self.apply(claim, page=page)
            except DuplicateClaim:
                result.duplicates.append(claim)
            except SameOrderConflict as error:
                held = self._held_groups.get(error.group)
                if held is None:
                    held = HeldGroup(
                        group=error.group,
                        reason=error.reason,
                    )
                    self._held_groups[error.group] = held
                held.claims.append(claim)
                if held not in result.held:
                    result.held.append(held)
            except ReconciliationRejected as error:
                result.rejected.append(RejectedClaim(claim=claim, reason=str(error)))
            else:
                result.applied.append(revision)

        return result

    def _group_signatures_conflict(self, claims: list[ReconciliationClaim]) -> bool:
        signatures: dict[int, set[str]] = {}
        for claim in claims:
            signatures.setdefault(claim.signature, set()).add(
                claim.old_location.variant
            )
        return any(len(variants) > 1 for variants in signatures.values())

    def apply(
        self, claim: ReconciliationClaim, *, page: ReconciliationPage | None = None
    ) -> Revision:
        """Verify a claim against its original nodes and append one revision."""
        if claim.digest in self._applied_claims:
            raise DuplicateClaim(claim.claim_id)
        verified = self.verify(claim, page=page)
        old_row = verified.old_row
        batch_row = verified.batch_row
        old_key = claim.old_location.key
        batch_key = claim.batch_location.key

        active_batch = self._active_by_batch.get(batch_key)
        if active_batch is not None:
            previous = self._revisions[active_batch - 1]
            if (
                previous.signature == claim.signature
                and previous.old_location.variant != claim.old_location.variant
                and claim.action == "accept"
            ):
                raise SameOrderConflict(
                    f"signature {claim.signature} sends "
                    f"{previous.old_location.variant!r} and "
                    f"{claim.old_location.variant!r} to official "
                    f"{claim.official!r}; only this group is held",
                    group=(claim.batch_location.edition, claim.official),
                )

        active_old = self._active_by_old.get(old_key)
        if claim.action == "accept":
            if active_old is not None:
                previous = self._revisions[active_old - 1]
                raise ReconciliationRejected(
                    f"{old_key} is already joined to {previous.official!r} "
                    f"by revision {previous.revision}; withdraw it first",
                    claim=claim.claim_id,
                )
            if active_batch is not None:
                previous = self._revisions[active_batch - 1]
                raise ReconciliationRejected(
                    f"official {claim.official!r} is already joined to "
                    f"{previous.old_location.variant!r} by revision "
                    f"{previous.revision}",
                    claim=claim.claim_id,
                )
            supersedes = None
        else:
            if active_old is None:
                raise ReconciliationRejected(
                    f"{old_key} has no accepted revision to withdraw",
                    claim=claim.claim_id,
                )
            previous = self._revisions[active_old - 1]
            if (
                previous.official != claim.official
                or previous.batch_location.key != batch_key
            ):
                raise ReconciliationRejected(
                    f"withdrawal names {claim.official!r}, but {old_key} is "
                    f"joined to {previous.official!r}",
                    claim=claim.claim_id,
                )
            supersedes = active_old

        duplicate_old = [
            source
            for source in self._old_sources[old_key]
            if source.page_id != old_row.page_id
        ]
        duplicate_batch = [
            source
            for source in self._batch_sources[batch_key]
            if source.page_id != batch_row.page_id
        ]
        revision = Revision(
            revision=len(self._revisions) + 1,
            claim_id=claim.claim_id,
            action=claim.action,
            signature=claim.signature,
            old_location=old_row.location,
            official=claim.official,
            batch_location=batch_row.location,
            supersedes=supersedes,
            old_source=old_row,
            batch_source=batch_row,
            claim_source={"page": claim.source_page, "path": claim.source_path},
            supplement_sources=[
                (source.page_id, source.node_path)
                for source in duplicate_old + duplicate_batch
            ],
        )
        self._revisions.append(revision)
        self._applied_claims.add(claim.digest)
        if claim.action == "accept":
            self._active_by_old[old_key] = revision.revision
            self._active_by_batch[batch_key] = revision.revision
        else:
            del self._active_by_old[old_key]
            del self._active_by_batch[batch_key]
        return revision

    def verify(
        self, claim: ReconciliationClaim, *, page: ReconciliationPage | None = None
    ) -> Verification:
        """Resolve every original node for a claim, without changing the ledger."""
        old_key = claim.old_location.key
        old_row = self._old_rows.get(old_key)
        if old_row is None:
            raise ReconciliationRejected(
                f"old location {old_key} is not in a loaded old catalog",
                claim=claim.claim_id,
            )
        self._check_old_row(old_row, claim)
        batch_key = claim.batch_location.key
        batch_row = self._batch_rows.get(batch_key)
        if batch_row is None:
            raise ReconciliationRejected(
                f"batch location {batch_key} is not in a loaded batch catalog",
                claim=claim.claim_id,
            )
        self._check_batch_row(batch_row, claim)
        if claim.old_location.position != old_row.location.position:
            raise ReconciliationRejected(
                "old position does not match the original row",
                claim=claim.claim_id,
            )
        if claim.old_location.description != old_row.location.description:
            raise ReconciliationRejected(
                "old description does not match the original row",
                claim=claim.claim_id,
            )
        if claim.batch_location.position != batch_row.location.position:
            raise ReconciliationRejected(
                "batch position does not match the original row",
                claim=claim.claim_id,
            )
        if claim.batch_location.description != batch_row.location.description:
            raise ReconciliationRejected(
                "batch description does not match the original row",
                claim=claim.claim_id,
            )
        if claim.official != batch_row.location.article:
            raise ReconciliationRejected(
                f"official number {claim.official!r} does not belong to the "
                f"batch row for {batch_row.location.variant!r}",
                claim=claim.claim_id,
            )
        if page is not None:
            self._check_claim_page(claim, page)
        return Verification(old_row=old_row, batch_row=batch_row)

    def _check_old_row(self, row: CatalogRow, claim: ReconciliationClaim) -> None:
        for source in self._old_sources[row.location.key]:
            selector = self._old_pages[source.page_id]
            nodes = selector.xpath(source.locator)
            if len(nodes) != 1:
                raise ReconciliationRejected(
                    f"original page {source.page_id} shows {len(nodes)} nodes "
                    f"for {row.location.variant!r}; expected exactly one",
                    claim=claim.claim_id,
                )
            live = _old_row_from_node(nodes[0], source.page_id)
            if live.location != row.location:
                raise ReconciliationRejected(
                    f"original node in {source.page_id} no longer matches "
                    f"{row.location.variant!r}",
                    claim=claim.claim_id,
                )

    def _check_batch_row(self, row: BatchRow, claim: ReconciliationClaim) -> None:
        for source in self._batch_sources[row.location.key]:
            selector = self._batch_pages[source.page_id]
            nodes = selector.xpath(source.locator)
            if len(nodes) != 1:
                raise ReconciliationRejected(
                    f"original batch page {source.page_id} shows "
                    f"{len(nodes)} nodes for {row.location.variant!r}; "
                    "expected exactly one",
                    claim=claim.claim_id,
                )
            live = _batch_row_from_node(nodes[0], source.page_id)
            if live.location != row.location:
                raise ReconciliationRejected(
                    f"original batch node in {source.page_id} no longer matches "
                    f"{row.location.variant!r}",
                    claim=claim.claim_id,
                )

    def _check_claim_page(
        self, claim: ReconciliationClaim, page: ReconciliationPage
    ) -> None:
        selector = self._reconciliation_pages.get(page.page_id)
        if selector is None:
            raise ReconciliationRejected(
                f"{page.page_id}: the reconciliation page was not loaded",
                claim=claim.claim_id,
            )
        locator = (
            "//div[@data-kind='acknowledgment' and "
            f"@data-claim-id={_xpath_literal(claim.claim_id)}]"
        )
        nodes = selector.xpath(locator)
        if len(nodes) != 1:
            raise ReconciliationRejected(
                f"reconciliation page shows {len(nodes)} nodes for claim "
                f"{claim.claim_id!r}; expected exactly one",
                claim=claim.claim_id,
            )
        live = _claim_from_node(nodes[0], page.page_id)
        if live.payload() != claim.payload():
            raise ReconciliationRejected(
                f"reconciliation page no longer reads claim {claim.claim_id!r} "
                "with the delivered values",
                claim=claim.claim_id,
            )
        if page.page_id != claim.source_page:
            raise ReconciliationRejected(
                "claim belongs to a different reconciliation page",
                claim=claim.claim_id,
            )

    def attribution_at(
        self,
        old_location: LocationKey,
        cutoff: int | None = None,
    ) -> Revision | None:
        """The attribution in force for one old location at a revision cutoff."""
        current: Revision | None = None
        for revision in self._revisions:
            if cutoff is not None and revision.revision > cutoff:
                break
            if revision.old_location.key != old_location:
                continue
            current = revision if revision.action == "accept" else None
        return current

    def official_at(
        self,
        old_location: LocationKey,
        cutoff: int | None = None,
    ) -> str | None:
        revision = self.attribution_at(old_location, cutoff)
        return revision.official if revision is not None else None

    def history(self, edition: str) -> list[Revision]:
        """Every transfer recorded for an old edition, withdrawals included."""
        return [
            revision
            for revision in self._revisions
            if revision.old_location.edition == edition
        ]

    def report_old(self, edition: str, cutoff: int | None = None) -> dict[str, object]:
        """A reproducible old-edition report at a revision cutoff."""
        rows: list[dict[str, object]] = []
        for row in self.old_rows(edition):
            revision = self.attribution_at(row.location.key, cutoff)
            rows.append(
                {
                    "variant": row.location.variant,
                    "position": row.location.position,
                    "description": row.location.description,
                    "source_node": row.node_path,
                    "source_page": row.page_id,
                    "official": revision.official if revision else None,
                    "revision": revision.revision if revision else None,
                    "evidence": revision.evidence if revision else None,
                }
            )
        return {
            "edition": edition,
            "cutoff": cutoff,
            "rows": rows,
            "history": [
                self._history_entry(revision)
                for revision in self.history(edition)
                if cutoff is None or revision.revision <= cutoff
            ],
        }

    def warehouse_rows(self, edition: str) -> list[dict[str, object]]:
        """Every distinct inbound row received for an old edition.

        Duplicate deliveries are one row with several source pages, so a
        supplement never disappears from the inbound count.
        """
        rows: list[dict[str, object]] = []
        for row in self.old_rows(edition):
            sources = self._old_sources[row.location.key]
            rows.append(
                {
                    "variant": row.location.variant,
                    "position": row.location.position,
                    "description": row.location.description,
                    "sources": [
                        {"page": source.page_id, "node": source.node_path}
                        for source in sources
                    ],
                }
            )
        return rows

    def _history_entry(self, revision: Revision) -> dict[str, object]:
        return {
            "revision": revision.revision,
            "claim": revision.claim_id,
            "action": revision.action,
            "variant": revision.old_location.variant,
            "official": revision.official,
            "supersedes": revision.supersedes,
            "evidence": revision.evidence,
        }

    def report_batch(
        self, edition: str, cutoff: int | None = None
    ) -> dict[str, object]:
        """A batch report naming the old row behind every official row."""
        groups: dict[str, dict[str, object]] = {}
        for row in self.batch_rows(edition):
            group = groups.setdefault(
                row.location.article,
                {"official": row.location.article, "rows": []},
            )
            revision = self._revision_for_batch(row.location.key, cutoff)
            assert isinstance(group["rows"], list)
            group["rows"].append(
                {
                    "variant": row.location.variant,
                    "position": row.location.position,
                    "description": row.location.description,
                    "source_node": row.node_path,
                    "source_page": row.page_id,
                    "old_variant": (
                        revision.old_location.variant if revision else None
                    ),
                    "old_location": (
                        {
                            "supplier": revision.old_location.supplier,
                            "article": revision.old_location.article,
                            "variant": revision.old_location.variant,
                            "position": revision.old_location.position,
                            "source_node": revision.old_source.node_path,
                        }
                        if revision
                        else None
                    ),
                    "revision": revision.revision if revision else None,
                    "evidence": revision.evidence if revision else None,
                }
            )
        return {"edition": edition, "cutoff": cutoff, "groups": list(groups.values())}

    def _revision_for_batch(
        self, batch_location: BatchKey, cutoff: int | None
    ) -> Revision | None:
        current: Revision | None = None
        for revision in self._revisions:
            if cutoff is not None and revision.revision > cutoff:
                break
            if revision.batch_location.key != batch_location:
                continue
            current = revision if revision.action == "accept" else None
        return current

    def publication(self, edition: str, cutoff: int | None = None) -> dict[str, object]:
        """Publish complete official groups; hold only the unresolved group."""
        groups: list[dict[str, object]] = []
        articles = sorted({row.location.article for row in self.batch_rows(edition)})
        for article in articles:
            rows = [
                row
                for row in self.batch_rows(edition)
                if row.location.article == article
            ]
            held = self._held_groups.get((edition, article))
            rows_out: list[dict[str, object]] = []
            complete = True
            for row in rows:
                revision = self._revision_for_batch(row.location.key, cutoff)
                if revision is None:
                    complete = False
                rows_out.append(
                    {
                        "variant": row.location.variant,
                        "official": article,
                        "old_variant": (
                            revision.old_location.variant if revision else None
                        ),
                        "revision": revision.revision if revision else None,
                    }
                )
            if held is not None:
                status = "held"
                reason = held.reason
            elif complete:
                status = "published"
                reason = None
            else:
                status = "pending"
                reason = "official row has no verified old attribution"
            groups.append(
                {
                    "official": article,
                    "status": status,
                    "reason": reason,
                    "rows": rows_out,
                }
            )
        return {"edition": edition, "groups": groups}
