"""Deterministic, replayable partition manifests for supplier deliveries.

The module models the step between a supplier directory tree and warehouse
fact partitions:

* Expand a supplier directory with :func:`expand_directory`, preserving whether
  the region level was ``omitted`` (legacy layout), explicitly named ``GLOBAL``,
  or named as a concrete region.  Entries whose layout cannot establish a
  region stay marked ``unknown`` rather than being guessed to be global.
* Identify a deliverable by the receipt number, original number and revision
  from the source receipt book.  File names or identical bytes are never
  sufficient identity.  Paths listed under the same receipt identity are one
  fact; the same original/revision under a different receipt is a different
  fact.
* Quarantine a path when its directory structure contradicts its declaration
  (region or original/revision) and leave already archived facts untouched.
* Append immutable revisions for expansion and corrections, read archived and
  pending partitions, and replay an earlier revision with the receipt book
  embedded in that revision.

The on-disk format is JSON, so a manifest can be read without any of the
objects that produced it.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from fsspec.core import split_protocol, url_to_fs
from fsspec.utils import stringify_path

__all__ = [
    "ARCHIVED",
    "DEFAULT_REGION",
    "GLOBAL",
    "GLOBAL_REGION",
    "OMITTED",
    "PENDING",
    "REGION",
    "UNKNOWN",
    "Attribution",
    "Credential",
    "Expansion",
    "FactEntry",
    "ManifestError",
    "PartitionManifest",
    "PartitionView",
    "Receipt",
    "ReceiptBook",
    "ReceiptLine",
    "ReceiptLineError",
    "Resolution",
    "SnapshotConflict",
    "build_manifest",
    "expand_directory",
    "expand_supplier",
    "read_manifest",
    "write_manifest",
]

GLOBAL_REGION = DEFAULT_REGION = "GLOBAL"

#: Warehouse partition names.
ARCHIVED = "archived"
PENDING = "pending"

#: Directory attribution values, identical to the :class:`Attribution` members.
OMITTED = "omitted"
UNKNOWN = "unknown"
REGION = "region"
GLOBAL = "global"

FORMAT = "fsspec-partition-manifest"
FORMAT_VERSION = 1

_CREDENTIAL_LIVE = "live"
_CREDENTIAL_ARCHIVED = "archived"
_MISSING = object()
_EXTENSIONS = {
    "avro",
    "csv",
    "json",
    "jsonl",
    "orc",
    "parquet",
    "tsv",
    "txt",
}


class ManifestError(ValueError):
    """Base error for malformed manifests and inconsistent receipt books."""


class ReceiptLineError(ManifestError):
    """A source receipt line is incomplete or internally contradictory."""


class SnapshotConflict(ManifestError):
    """An archived snapshot would be replaced."""


class Attribution(StrEnum):
    """How the supplier directory represents the region.

    ``OMITTED``
        The legacy layout omitted the region level.  The fact belongs to the
        default region by convention, but the omission remains visible.
    ``GLOBAL``
        The layout explicitly says ``GLOBAL``.
    ``REGION``
        The layout explicitly names a concrete region.
    ``UNKNOWN``
        The layout cannot establish the region; it is neither legacy nor an
        explicit global declaration.
    """

    OMITTED = OMITTED
    GLOBAL = GLOBAL
    REGION = REGION
    UNKNOWN = UNKNOWN


@dataclass(frozen=True)
class ReceiptLine:
    """One line of the source receipt book.

    ``receipt`` is the receipt number.  Several lines can share it when a
    single delivery arrived through several physical paths.  ``original`` and
    ``revision`` are the signed deliverable identity.  ``region`` is the
    region declared by the receiving scope and is checked against the
    directory structure during expansion.

    ``region_declared``
        Whether the line explicitly supplies a region.  A missing ``region``
        on a line whose scope is ``North`` would otherwise be indistinguishable
        from a line that deliberately omits region checking, so callers should
        set this to ``False`` only when the receipt genuinely has no region.
        When omitted, a non-empty ``region`` implies a declaration.
    """

    path: str
    receipt: str
    original: str
    revision: str
    region: str | None = None
    region_declared: bool | None = None
    source: str = "receipt-book"

    def __post_init__(self):
        if not isinstance(self.path, str) or not self.path:
            raise ReceiptLineError("receipt path must be a non-empty string")
        if isinstance(self.receipt, bool) or not isinstance(self.receipt, (str, int)):
            raise ReceiptLineError("receipt number must be a string or integer")
        if not str(self.receipt):
            raise ReceiptLineError("receipt number cannot be empty")
        for name in ("original", "revision"):
            value = getattr(self, name)
            if not isinstance(value, (str, int)) or not str(value):
                raise ReceiptLineError(f"{name} must be a non-empty value")
        object.__setattr__(self, "receipt", str(self.receipt))
        object.__setattr__(self, "original", str(self.original))
        object.__setattr__(self, "revision", str(self.revision))
        if self.region is not None and not str(self.region):
            raise ReceiptLineError("region cannot be empty when given")
        if self.region_declared is None:
            object.__setattr__(self, "region_declared", self.region is not None)
        elif self.region is None and self.region_declared:
            raise ReceiptLineError("region_declared requires a region value")

    @property
    def identity(self):
        """The signed ``original@revision`` identity."""
        return f"{self.original}@{self.revision}"

    @property
    def declared_region(self):
        """The declared region, or ``None`` when not declared."""
        return self.region if self.region_declared else None

    def to_dict(self):
        out = {
            "path": self.path,
            "receipt": self.receipt,
            "original": self.original,
            "revision": self.revision,
            "source": self.source,
        }
        if self.region is not None:
            out["region"] = self.region
            if not self.region_declared:
                out["region_declared"] = False
        return out


Receipt = ReceiptLine
"""Alias for callers that speak of receipt lines as receipts."""


class ReceiptBook:
    """The source receipt authority for a delivery.

    A book is deliberately not a content index.  It answers two questions:
    which physical paths signed one ``original@revision`` under which receipt
    number, and what region the receiver declared for that path.
    """

    def __init__(self, lines=(), *, source="receipt-book"):
        self.source = source
        self._lines: list[ReceiptLine] = []
        self._by_path: dict[str, list[ReceiptLine]] = {}
        self._by_identity: dict[tuple[str, str, str], list[ReceiptLine]] = {}
        for line in lines:
            self.add(line)

    @classmethod
    def from_lines(cls, lines):
        return cls(lines)

    @classmethod
    def from_json(cls, value):
        """Rebuild a book from ``to_dict`` output or a plain line list."""
        if isinstance(value, Mapping):
            if "lines" in value:
                return cls(value["lines"], source=value.get("source", "receipt-book"))
            if {"path", "receipt", "original", "revision"} & set(value):
                return cls([value])
            raise ManifestError("receipt book object requires a 'lines' array")
        if value is None:
            return cls()
        return cls(value)

    def __len__(self):
        return len(self._lines)

    def __iter__(self):
        return iter(self._lines)

    def __bool__(self):
        return bool(self._lines)

    def __repr__(self):
        return f"ReceiptBook({len(self._lines)} lines)"

    def add(self, line):
        if isinstance(line, ReceiptLine):
            normalized = line
        elif isinstance(line, Mapping):
            try:
                normalized = ReceiptLine(**dict(line))
            except TypeError as exc:
                raise ReceiptLineError(f"invalid receipt line: {line!r}") from exc
        else:
            raise TypeError("receipt lines must be ReceiptLine or mappings")
        self._lines.append(normalized)
        self._by_path.setdefault(normalized.path, []).append(normalized)
        self._by_identity.setdefault(
            (normalized.receipt, normalized.original, normalized.revision), []
        ).append(normalized)
        return normalized

    def lines(self, *, receipt=None):
        """All lines, optionally restricted to one receipt number."""
        if receipt is None:
            return list(self._lines)
        return [line for line in self._lines if line.receipt == str(receipt)]

    def lookup(self, receipt, original, revision):
        """Lines for an exact receipt-scoped deliverable identity."""
        key = (str(receipt), str(original), str(revision))
        return list(self._by_identity.get(key, ()))

    def by_path(self, path, *, root=None, fs=None):
        """Lines naming the same physical path as ``path``.

        Matching is over the complete set of equivalent forms (protocol
        stripped, leading slash removed, supplier-root relative), not a single
        shortened key, so ``/new/North/a@1.csv`` cannot accidentally match a
        different tree's relative ``North/a@1.csv``.
        """
        targets = _path_match_keys(path, root=root, fs=fs)
        return [
            line
            for line in self._lines
            if targets & _path_match_keys(line.path, root=root, fs=fs)
        ]

    def to_dict(self):
        return {
            "source": self.source,
            "lines": [line.to_dict() for line in self._lines],
        }

    def to_json(self):
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    @property
    def digest(self):
        return hashlib.sha256(self.to_json().encode()).hexdigest()


@dataclass(frozen=True)
class Credential:
    """The receipt authority adopted for a fact.

    ``source`` is ``live`` when the credential came from the receipt book
    supplied for this expansion, or ``archived`` when it came from the book
    embedded in the manifest revision being replayed.
    """

    receipt: str
    source: str
    path: str | None = None
    region: str | None = None

    def to_dict(self):
        out = {"receipt": self.receipt, "source": self.source}
        if self.path is not None:
            out["path"] = self.path
        if self.region is not None:
            out["region"] = self.region
        return out

    @classmethod
    def from_dict(cls, value):
        if isinstance(value, Credential):
            return value
        return cls(**dict(value))


@dataclass(frozen=True)
class FactEntry:
    """One deliverable that may enter the warehouse fact table."""

    path: str
    sources: tuple[str, ...]
    original: str
    revision: str
    region: str | None
    attribution: Attribution
    receipt: str
    credential: Credential
    status: str = ARCHIVED
    corrected_from: Mapping[str, Any] | None = None

    def __post_init__(self):
        if not isinstance(self.attribution, Attribution):
            object.__setattr__(self, "attribution", Attribution(self.attribution))
        if isinstance(self.credential, Mapping):
            object.__setattr__(
                self, "credential", Credential.from_dict(self.credential)
            )
        if not self.sources:
            object.__setattr__(self, "sources", (self.path,))
        elif self.path not in self.sources:
            object.__setattr__(self, "sources", (self.path, *self.sources))
        if self.status not in {ARCHIVED, PENDING}:
            raise ManifestError(f"invalid fact status {self.status!r}")

    @property
    def identity(self):
        """The signed original number and revision, independent of receipt."""
        return f"{self.original}@{self.revision}"

    @property
    def key(self):
        """The receipt-scoped identity that makes two paths one fact."""
        return (self.receipt, self.original, self.revision)

    @property
    def partition(self):
        """The effective fact-table region.

        Legacy omissions use the default region.  Unknown attribution remains
        ``unknown`` so it cannot masquerade as an explicit global delivery.
        """
        if self.region is not None:
            return self.region
        if self.attribution == Attribution.OMITTED:
            return DEFAULT_REGION
        return UNKNOWN

    @property
    def source_paths(self):
        return list(self.sources)

    def to_dict(self):
        out = {
            "path": self.path,
            "sources": list(self.sources),
            "original": self.original,
            "revision": self.revision,
            "identity": self.identity,
            "receipt": self.receipt,
            "credential": self.credential.to_dict(),
            "region": self.region,
            "attribution": self.attribution.value,
            "partition": self.partition,
            "status": self.status,
        }
        if self.corrected_from is not None:
            out["corrected_from"] = dict(self.corrected_from)
        return out

    @classmethod
    def from_dict(cls, value):
        params = dict(value)
        params.pop("identity", None)
        params.pop("partition", None)
        params["sources"] = tuple(params.get("sources", ()))
        params["credential"] = Credential.from_dict(params["credential"])
        return cls(**params)


@dataclass(frozen=True)
class QuarantinedEntry:
    """A path held out of the fact table pending verification."""

    path: str
    reason: str
    original: str | None = None
    revision: str | None = None
    region: str | None = None
    attribution: Attribution = Attribution.UNKNOWN
    receipt: str | None = None
    declared_region: str | None = None
    observed_region: str | None = None
    declared_identity: str | None = None
    observed_identity: str | None = None
    status: str = PENDING

    def __post_init__(self):
        if not isinstance(self.attribution, Attribution):
            object.__setattr__(self, "attribution", Attribution(self.attribution))

    @property
    def identity(self):
        return self.declared_identity or self.observed_identity

    def to_dict(self):
        return {
            "path": self.path,
            "reason": self.reason,
            "original": self.original,
            "revision": self.revision,
            "identity": self.identity,
            "receipt": self.receipt,
            "region": self.region,
            "attribution": self.attribution.value,
            "declared_region": self.declared_region,
            "observed_region": self.observed_region,
            "declared_identity": self.declared_identity,
            "observed_identity": self.observed_identity,
            "status": self.status,
        }

    @classmethod
    def from_dict(cls, value):
        params = dict(value)
        params.pop("identity", None)
        return cls(**params)

    @property
    def declared(self):
        return {"region": self.declared_region, "identity": self.declared_identity}

    @property
    def observed(self):
        return {"region": self.observed_region, "identity": self.observed_identity}


@dataclass(frozen=True)
class Resolution:
    """The facts and pending items matching a query.

    ``facts`` report the actual physical source paths; ``credentials`` maps
    each primary path to the receipt authority the fact adopted.
    """

    facts: tuple[FactEntry, ...] = ()
    quarantine: tuple[QuarantinedEntry, ...] = ()

    def __iter__(self):
        return iter(self.facts)

    def __len__(self):
        return len(self.facts)

    @property
    def credentials(self):
        return {fact.path: fact.credential for fact in self.facts}

    def to_dict(self):
        return {
            "facts": [fact.to_dict() for fact in self.facts],
            "quarantine": [entry.to_dict() for entry in self.quarantine],
        }


@dataclass(frozen=True)
class Expansion:
    """The outcome of expanding one supplier directory."""

    root: str
    facts: tuple[FactEntry, ...] = ()
    quarantine: tuple[QuarantinedEntry, ...] = ()
    receipts: ReceiptBook = field(default_factory=ReceiptBook)

    def __iter__(self):
        return iter(self.facts)

    def __len__(self):
        return len(self.facts)


@dataclass(frozen=True)
class ManifestRevision:
    """One immutable revision of a partition manifest."""

    revision: int
    operation: str
    snapshot: str | None
    facts: tuple[FactEntry, ...]
    quarantine: tuple[QuarantinedEntry, ...]
    receipts: Mapping[str, Any]
    created_at: str
    note: str | None = None
    provenance: Mapping[str, Any] = field(default_factory=dict)

    @property
    def digest(self):
        payload = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()

    def receipt_book(self):
        return ReceiptBook.from_json(self.receipts)

    def to_dict(self):
        out = {
            "revision": self.revision,
            "operation": self.operation,
            "snapshot": self.snapshot,
            "created_at": self.created_at,
            "facts": [fact.to_dict() for fact in self.facts],
            "quarantine": [entry.to_dict() for entry in self.quarantine],
            "receipts": self.receipts,
            "provenance": dict(self.provenance),
        }
        if self.note is not None:
            out["note"] = self.note
        return out

    @classmethod
    def from_dict(cls, value):
        if not isinstance(value, Mapping):
            raise ManifestError("manifest revision must be an object")
        if "facts" not in value:
            raise ManifestError("manifest revision requires a 'facts' array")
        return cls(
            revision=int(value["revision"]),
            operation=value.get("operation", "unknown"),
            snapshot=value.get("snapshot"),
            facts=tuple(FactEntry.from_dict(item) for item in value["facts"]),
            quarantine=tuple(
                QuarantinedEntry.from_dict(item) for item in value.get("quarantine", ())
            ),
            receipts=dict(
                value.get("receipts") or {"source": "receipt-book", "lines": []}
            ),
            created_at=value.get("created_at") or _now(),
            note=value.get("note"),
            provenance=dict(value.get("provenance") or {}),
        )


class PartitionView:
    """Read-only facts and pending items from one manifest partition."""

    def __init__(self, name, *, facts=(), quarantine=(), receipts=None, revision=None):
        self.name = name
        self.facts = tuple(facts)
        self.quarantine = tuple(quarantine)
        self.receipts = receipts or ReceiptBook()
        self.revision = revision

    def __iter__(self):
        return iter(self.facts)

    def __len__(self):
        return len(self.facts)

    def __repr__(self):
        return f"PartitionView({self.name!r}, facts={len(self.facts)}, pending={len(self.quarantine)})"

    def find(
        self,
        *,
        path=None,
        source=None,
        original=None,
        revision=None,
        receipt=None,
        identity=None,
        region=None,
        attribution=None,
    ):
        """All facts matching any combination of path and identity fields."""
        out = []
        for fact in self.facts:
            if path is not None and path not in fact.sources and path != fact.path:
                continue
            if source is not None and source not in fact.sources:
                continue
            if original is not None and fact.original != str(original):
                continue
            if revision is not None and fact.revision != str(revision):
                continue
            if receipt is not None and fact.receipt != str(receipt):
                continue
            if identity is not None and fact.identity != identity:
                continue
            if region is not None and fact.region != region:
                continue
            if attribution is not None and fact.attribution != Attribution(attribution):
                continue
            out.append(fact)
        return out

    def lookup(self, **kwargs):
        return self.find(**kwargs)

    def for_path(self, path):
        return self.find(path=path)

    def to_dict(self):
        return {
            "partition": self.name,
            "revision": self.revision,
            "facts": [fact.to_dict() for fact in self.facts],
            "quarantine": [entry.to_dict() for entry in self.quarantine],
        }

    @property
    def credentials(self):
        """The credential adopted by each fact, keyed by its primary path."""
        return {fact.path: fact.credential for fact in self.facts}


class PartitionManifest:
    """An append-only sequence of partition-manifest revisions."""

    def __init__(self, revisions=()):
        self._revisions = list(revisions)

    def __len__(self):
        return len(self._revisions)

    def resolve(self, *, path=None, receipt=None, identity=None, revision=None):
        """Resolve paths to actual source paths and the adopted credential.

        Searches the archived partition first and then the pending partition.
        Returns a :class:`Resolution` with every matching fact and every
        matching quarantined entry, so callers can see both what was filed and
        what is still awaiting verification.  When nothing matches, the result
        is empty rather than an error.
        """
        facts = []
        for name in (ARCHIVED, PENDING):
            view = self.partition(name, revision=revision)
            facts.extend(
                view.find(
                    path=path,
                    receipt=receipt,
                    identity=identity,
                )
            )
        held = []
        for name in (ARCHIVED, PENDING):
            view = self.partition(name, revision=revision)
            for entry in view.quarantine:
                if path is not None and entry.path != path:
                    continue
                if receipt is not None and entry.receipt != str(receipt):
                    continue
                if identity is not None and entry.identity != identity:
                    continue
                held.append(entry)
        return Resolution(facts=tuple(facts), quarantine=tuple(held))

    def __repr__(self):
        return f"PartitionManifest({len(self._revisions)} revisions)"

    @property
    def revisions(self):
        return list(self._revisions)

    @property
    def latest(self):
        return self._revisions[-1] if self._revisions else None

    @property
    def head(self):
        return self.latest

    @property
    def next_revision(self):
        return max((item.revision for item in self._revisions), default=0) + 1

    def revision(self, number):
        for item in self._revisions:
            if item.revision == int(number):
                return item
        raise KeyError(number)

    def receipt_book(self, revision=None):
        """The receipt book embedded in the selected revision."""
        return self._selected(revision).receipt_book()

    def append(
        self,
        expansion,
        *,
        note=None,
        provenance=None,
        operation="expand",
        revision=None,
    ):
        """Append an expansion, retaining all prior facts."""
        if not isinstance(expansion, Expansion):
            raise TypeError("append expects an Expansion")
        old = self.latest
        facts = _merge_facts(old.facts if old else (), expansion.facts)
        quarantine = _merge_quarantine(
            old.quarantine if old else (), expansion.quarantine
        )
        book = expansion.receipts or (old.receipt_book() if old else ReceiptBook())
        item = self._new_revision(
            operation=operation,
            snapshot=expansion.root,
            facts=facts,
            quarantine=quarantine,
            receipts=book,
            note=note,
            provenance=provenance,
            revision=revision,
        )
        self._revisions.append(item)
        return item

    append_expansion = append
    record_expansion = append
    add = append

    def correct(
        self,
        target,
        *,
        region=_MISSING,
        attribution=None,
        note=None,
        revision=None,
    ):
        """Append a correction revision for one fact's directory attribution.

        ``target`` is a primary path, any physical source path, or a
        ``receipt:original@revision`` identity.  Facts lacking the receipt
        prefix are matched by ``original@revision`` only when unambiguous.
        Previous revisions retain their original attribution.
        """
        old = self.latest
        if old is None:
            raise ManifestError("cannot correct an empty manifest")
        index = _target_index(old.facts, target)
        if region is _MISSING and attribution is None:
            raise ValueError("a correction requires region= or attribution=")
        fact = old.facts[index]
        changes: dict[str, Any] = {
            "corrected_from": {
                "revision": old.revision,
                "region": fact.region,
                "attribution": fact.attribution.value,
            }
        }
        if attribution is not None:
            changes["attribution"] = Attribution(attribution)
        if region is not _MISSING:
            changes["region"] = region
            if attribution is None:
                if region == GLOBAL_REGION:
                    changes["attribution"] = Attribution.GLOBAL
                elif region is None:
                    changes["attribution"] = Attribution.OMITTED
                else:
                    changes["attribution"] = Attribution.REGION
        corrected = _replace_fact(fact, **changes)
        facts = list(old.facts)
        facts[index] = corrected
        item = self._new_revision(
            operation="correct",
            snapshot=old.snapshot,
            facts=facts,
            quarantine=old.quarantine,
            receipts=old.receipt_book(),
            note=note,
            provenance=old.provenance,
            revision=revision,
        )
        self._revisions.append(item)
        return item

    correct_attribution = correct

    def partition(self, name=ARCHIVED, *, revision=None):
        """Read the archived or pending partition of one revision."""
        item = self._selected(revision)
        name = _partition_name(name)
        if name == ARCHIVED:
            facts = [fact for fact in item.facts if fact.status == ARCHIVED]
            quarantine = ()
        elif name == PENDING:
            facts = [fact for fact in item.facts if fact.status == PENDING]
            quarantine = item.quarantine
        else:
            facts = [fact for fact in item.facts if fact.partition == name]
            quarantine = ()
        return PartitionView(
            name,
            facts=facts,
            quarantine=quarantine,
            receipts=item.receipt_book(),
            revision=item.revision,
        )

    def archived(self, *, revision=None):
        return self.partition(ARCHIVED, revision=revision)

    def pending(self, *, revision=None):
        return self.partition(PENDING, revision=revision)

    def quarantine(self, *, revision=None):
        return list(self._selected(revision).quarantine)

    def facts(self, *, revision=None, partition=ARCHIVED):
        return self.partition(partition, revision=revision).facts

    def replay(self, revision=None, *, receipts=None):
        """Read an archived revision using its embedded receipt book.

        When ``receipts`` is given, the caller can inspect the revision through
        a different book, but the default is deliberately the book stored with
        that revision.  Adopted credentials are marked ``archived``.
        """
        item = self._selected(revision)
        book = (
            item.receipt_book()
            if receipts is None
            else (
                receipts if isinstance(receipts, ReceiptBook) else ReceiptBook(receipts)
            )
        )
        facts = []
        for fact in item.facts:
            credential = _credential_from_book(fact, book, source=_CREDENTIAL_ARCHIVED)
            facts.append(_replace_fact(fact, credential=credential))
        return PartitionView(
            f"revision-{item.revision}",
            facts=facts,
            quarantine=item.quarantine,
            receipts=book,
            revision=item.revision,
        )

    replay_revision = replay

    def write(self, path, *, fs=None):
        """Write the full revision history to ``path``.

        The document is internally append-only, so updating the same path
        preserves every earlier revision.  Use :meth:`write_snapshot` when a
        separate archive copy must never be replaced.
        """
        if fs is None:
            fs, path = url_to_fs(path)
        _ensure_parent(fs, path)
        fs.pipe_file(path, self.to_json().encode())
        return path

    def write_snapshot(self, path, *, fs=None, revision=None):
        """Write one revision to a new path, refusing to replace an archive."""
        item = self._selected(revision)
        document = {
            "format": FORMAT,
            "version": FORMAT_VERSION,
            "revisions": [item.to_dict()],
        }
        if fs is None:
            fs, path = url_to_fs(path)
        if fs.exists(path):
            raise SnapshotConflict(f"refusing to replace archived manifest at {path}")
        _ensure_parent(fs, path)
        fs.pipe_file(path, json.dumps(document, sort_keys=True, indent=2).encode())
        return path

    def to_dict(self, *, revision=None):
        revisions = (
            [self._selected(revision).to_dict()]
            if revision is not None
            else [item.to_dict() for item in self._revisions]
        )
        return {
            "format": FORMAT,
            "version": FORMAT_VERSION,
            "revisions": revisions,
        }

    def to_json(self, *, revision=None):
        return json.dumps(self.to_dict(revision=revision), sort_keys=True, indent=2)

    @property
    def digest(self):
        return hashlib.sha256(self.to_json().encode()).hexdigest()

    @classmethod
    def from_dict(cls, value):
        if not isinstance(value, Mapping):
            raise ManifestError("manifest must be a JSON object")
        if value.get("format", FORMAT) != FORMAT:
            raise ManifestError(f"unrecognised manifest format {value.get('format')!r}")
        if int(value.get("version", FORMAT_VERSION)) > FORMAT_VERSION:
            raise ManifestError("manifest uses a newer format version")
        raw = value.get("revisions")
        if raw is None:
            raw = [value]
        revisions = [ManifestRevision.from_dict(item) for item in raw]
        numbers = [item.revision for item in revisions]
        if numbers != sorted(numbers) or len(numbers) != len(set(numbers)):
            raise ManifestError("manifest revisions must be unique and ordered")
        return cls(revisions)

    @classmethod
    def from_json(cls, value):
        if isinstance(value, bytes):
            value = value.decode()
        if isinstance(value, str):
            value = json.loads(value)
        return cls.from_dict(value)

    @classmethod
    def read(cls, path, *, fs=None):
        if fs is None:
            fs, path = url_to_fs(path)
        return cls.from_json(fs.cat_file(path))

    def _new_revision(
        self,
        *,
        operation,
        snapshot,
        facts,
        quarantine,
        receipts,
        note,
        provenance,
        revision,
    ):
        number = self.next_revision if revision is None else int(revision)
        if number <= max((item.revision for item in self._revisions), default=0):
            raise ManifestError("revision numbers must increase")
        return ManifestRevision(
            revision=number,
            operation=operation,
            snapshot=snapshot,
            facts=tuple(facts),
            quarantine=tuple(quarantine),
            receipts=receipts.to_dict(),
            created_at=_now(),
            note=note,
            provenance=dict(provenance or {}),
        )

    def _selected(self, revision):
        if revision is None:
            item = self.latest
        else:
            item = self.revision(revision)
        if item is None:
            raise ManifestError("manifest has no revisions")
        return item


Manifest = PartitionManifest


def expand_directory(
    path,
    *,
    fs=None,
    receipts=None,
    receipt=None,
    region_names=None,
    global_region=GLOBAL_REGION,
    layout="auto",
    unknown_status=PENDING,
    include_unreceipted=False,
    region_depth=1,
    attributed=None,
) -> Expansion:
    """Expand a supplier directory into facts and quarantined paths.

    Parameters
    ----------
    path : str
        Supplier directory, as a URL or a backend path when ``fs`` is given.
    fs : AbstractFileSystem, optional
        Backend holding the directory.  When omitted, ``path`` is resolved
        with :func:`fsspec.core.url_to_fs`.
    receipts : ReceiptBook, iterable of lines, or mapping
        Source receipt book.  Paths absent from it cannot be archived unless
        ``include_unreceipted`` is true; they remain pending.
    receipt : str or int, optional
        Restrict the expansion to one receipt number.  Paths signed under
        another receipt are then pending rather than silently ignored.
    region_names : iterable of str, optional
        Concrete region names for the new layout.  When given, only these
        names establish a region; other directories do not get guessed as one.
        ``GLOBAL`` is always recognised.
    global_region : str
        Name of the explicit global/default region.  Defaults to ``GLOBAL``.
    layout : {"auto", "legacy", "new"}
        ``legacy``
            The supplier always omits the region level.  Every path is
            attributed ``omitted``; no directory is interpreted as a region.
        ``new``
            The supplier always writes a region level.  ``GLOBAL`` is an
            explicit global delivery, a listed region is a concrete region,
            an unlisted directory has unknown attribution, and a file directly
            under the supplier root is quarantined as ``region_omitted``.
        ``auto``
            There is no directory above the file: ``omitted`` (legacy).
            Otherwise the region level is read as in ``new``.
    unknown_status : {"pending", "archived"}
        Status of a receipted fact whose directory cannot establish its region.
        Pending is the default so unresolved attribution cannot enter the
        archived partition accidentally.
    include_unreceipted : bool
        When true, paths without a receipt line still become pending facts
        (with a synthetic receipt scope) rather than quarantined.
    region_depth : int
        Depth of the region directory below ``path`` (1-based).  Most supplier
        trees put the region immediately below the supplier root; layouts with
        a leading date or feed directory can use ``2``.
    attributed : callable, optional
        ``attributed(relative_path) -> bool`` decides whether a path is a
        deliverable at all (for example filtering a ``_SUCCESS`` sidecar).  The
        default treats every file that matches ``original@revision`` as one.
    """
    if fs is None:
        fs, path = url_to_fs(path)
    root = _backend_path(fs, path)
    book = (
        receipts
        if isinstance(receipts, ReceiptBook)
        else ReceiptBook.from_json(receipts)
    )
    if not fs.exists(root):
        raise FileNotFoundError(root)
    if unknown_status not in {PENDING, ARCHIVED}:
        raise ValueError("unknown_status must be 'pending' or 'archived'")
    if region_depth < 1:
        raise ValueError("region_depth must be at least 1")
    if layout not in {"auto", "legacy", "new"}:
        raise ValueError("layout must be 'auto', 'legacy' or 'new'")
    regions = None if region_names is None else {str(name) for name in region_names}

    facts = []
    quarantine = []
    for relative in _list_files(fs, root):
        if attributed is not None and not attributed(relative):
            continue
        fact, held = _resolve(
            relative,
            root=root,
            fs=fs,
            book=book,
            receipt=None if receipt is None else str(receipt),
            regions=regions,
            global_region=global_region,
            unknown_status=unknown_status,
            include_unreceipted=include_unreceipted,
            region_depth=region_depth,
            layout=layout,
        )
        if held is not None:
            quarantine.append(held)
        elif fact is not None:
            facts.append(fact)
    return Expansion(
        root=root,
        facts=tuple(_merge_within_expansion(facts)),
        quarantine=tuple(sorted(quarantine, key=lambda item: item.path)),
        receipts=book,
    )


expand_supplier = expand_directory


def build_manifest(
    path, *, fs=None, receipts=None, note=None, **kwargs
) -> PartitionManifest:
    """Expand a directory into a single-revision manifest."""
    expansion = expand_directory(path, fs=fs, receipts=receipts, **kwargs)
    manifest = PartitionManifest()
    manifest.append(expansion, operation="expand", note=note)
    return manifest


def write_manifest(
    path, manifest=None, *, fs=None, supplier=None, overwrite=True, **kwargs
):
    """Write a partition manifest document.

    ``path`` is always the manifest destination.  Pass ``manifest=`` to write
    an existing document, or ``supplier=`` (plus any expansion options) to
    expand and write in one step.  The supplier directory is never inferred
    from the manifest path.
    """
    if manifest is None:
        if supplier is None:
            raise ValueError("supplier= is required when manifest= is omitted")
        manifest = build_manifest(supplier, fs=fs, **kwargs)
    if not overwrite:
        target_fs = fs
        target = path
        if target_fs is None:
            target_fs, target = url_to_fs(target)
        if target_fs.exists(target):
            raise SnapshotConflict(f"refusing to replace manifest at {target}")
    return manifest.write(path, fs=fs)


def read_manifest(path, *, fs=None) -> PartitionManifest:
    """Alias for :meth:`PartitionManifest.read`."""
    return PartitionManifest.read(path, fs=fs)


def _backend_path(fs, path):
    path = stringify_path(path)
    if hasattr(fs, "_strip_protocol"):
        return fs._strip_protocol(path)
    protocol, bare = split_protocol(path)
    return bare if protocol else path


def _list_files(fs, root):
    details = fs.find(root, withdirs=False, detail=True)
    if isinstance(details, Mapping):
        names = list(details)
    else:
        names = [
            item["name"] if isinstance(item, Mapping) else item for item in details
        ]
    prefix = root.rstrip("/") + "/" if root else "/"
    out = []
    for name in names:
        if root and name == root:
            continue
        if root and name.startswith(prefix):
            relative = name[len(prefix) :]
        elif not root:
            relative = name.lstrip("/")
        else:
            relative = name.lstrip("/")
        if relative and not fs.isdir(name):
            out.append(relative)
    return sorted(set(out))


def _resolve(
    relative,
    *,
    root,
    fs,
    book,
    receipt,
    regions,
    global_region,
    unknown_status,
    include_unreceipted,
    region_depth,
    layout,
):
    full_path = _join(root, relative)
    observed_original, observed_revision = _identity_from_name(relative)
    observed_region, attribution = _region_from_path(
        relative,
        regions=regions,
        global_region=global_region,
        region_depth=region_depth,
        layout=layout,
    )
    signed = book.by_path(full_path, root=root, fs=fs)
    if receipt is not None:
        signed = [line for line in signed if line.receipt == receipt]
    declared = signed[0] if signed else None

    if observed_original is None and declared is None:
        # A sidecar such as _SUCCESS, a manifest or a checksum file: it has
        # neither a structural identity nor a receipt identity, so it is not a
        # deliverable and must not pollute the quarantine.
        return None, None
    if declared is None:
        declared_original, declared_revision = observed_original, observed_revision
        declared_region = None
        declared_receipt = None
    else:
        declared_original = declared.original
        declared_revision = declared.revision
        declared_region = declared.declared_region
        declared_receipt = declared.receipt

    observed_identity = _identity(observed_original, observed_revision)
    declared_identity = _identity(declared_original, declared_revision)

    if observed_original is None:
        return None, _quarantine(
            full_path,
            "unparseable_identity",
            observed_region=observed_region,
            observed_identity=observed_identity,
            attribution=attribution,
            receipt=declared_receipt,
            declared_region=declared_region,
            declared_identity=declared_identity,
        )
    if declared is None:
        if not include_unreceipted:
            return None, _quarantine(
                full_path,
                "unreceipted",
                original=observed_original,
                revision=observed_revision,
                observed_region=observed_region,
                observed_identity=observed_identity,
                attribution=attribution,
            )
        declared_original = observed_original
        declared_revision = observed_revision
        declared_receipt = f"unsigned:{observed_original}@{observed_revision}"
    if (
        observed_original,
        observed_revision,
    ) != (
        declared_original,
        declared_revision,
    ):
        return None, _quarantine(
            full_path,
            "identity_mismatch",
            original=declared_original,
            revision=declared_revision,
            observed_region=observed_region,
            observed_identity=observed_identity,
            attribution=attribution,
            receipt=declared_receipt,
            declared_region=declared_region,
            declared_identity=declared_identity,
        )
    if (
        declared_region is not None
        and observed_region is not None
        and declared_region != observed_region
    ):
        return None, _quarantine(
            full_path,
            "region_mismatch",
            original=declared_original,
            revision=declared_revision,
            observed_region=observed_region,
            observed_identity=observed_identity,
            attribution=attribution,
            receipt=declared_receipt,
            declared_region=declared_region,
            declared_identity=declared_identity,
        )
    if (
        declared_region is not None
        and observed_region is None
        and attribution == Attribution.UNKNOWN
    ):
        return None, _quarantine(
            full_path,
            "region_omitted",
            original=declared_original,
            revision=declared_revision,
            observed_region=observed_region,
            observed_identity=observed_identity,
            attribution=attribution,
            receipt=declared_receipt,
            declared_region=declared_region,
            declared_identity=declared_identity,
        )

    status = ARCHIVED
    if attribution == Attribution.UNKNOWN:
        status = unknown_status
    if declared is None:
        # An included, unsigned path is never a warehouse fact: it has no
        # receipt authority, even though it remains reviewable.
        status = PENDING
    # A receipt may name a region when the old layout omitted the directory.
    # The omission stays visible in ``attribution``; the region itself comes
    # from the signed scope, never from bytes or a guess.
    effective_region = observed_region
    if (
        effective_region is None
        and declared_region is not None
        and attribution == Attribution.OMITTED
        and declared_region != global_region
    ):
        effective_region = declared_region
    credential = Credential(
        receipt=declared_receipt,
        source=_CREDENTIAL_LIVE,
        path=declared.path if declared is not None else None,
        region=declared_region,
    )
    return (
        FactEntry(
            path=full_path,
            sources=(full_path,),
            original=declared_original,
            revision=declared_revision,
            region=effective_region,
            attribution=attribution,
            receipt=declared_receipt,
            credential=credential,
            status=status,
        ),
        None,
    )


def _quarantine(
    path,
    reason,
    *,
    original=None,
    revision=None,
    observed_region=None,
    observed_identity=None,
    attribution=Attribution.UNKNOWN,
    receipt=None,
    declared_region=None,
    declared_identity=None,
):
    return QuarantinedEntry(
        path=path,
        reason=reason,
        original=original,
        revision=revision,
        region=observed_region,
        attribution=attribution,
        receipt=receipt,
        declared_region=declared_region,
        observed_region=observed_region,
        declared_identity=declared_identity,
        observed_identity=observed_identity,
    )


def _identity_from_name(path):
    name = posixpath.basename(path)
    if "@" not in name:
        return None, None
    original, revision = name.rsplit("@", 1)
    if not original:
        return None, None
    if "." in revision:
        stem, suffix = revision.rsplit(".", 1)
        if suffix.lower() in _EXTENSIONS and stem:
            revision = stem
    if not revision:
        return None, None
    return original, revision


def _identity(original, revision):
    if original is None:
        return None
    return f"{original}@{revision}" if revision is not None else f"{original}@"


def _region_from_path(relative, *, regions, global_region, region_depth, layout):
    """Read the region directory, preserving the three attribution cases."""
    parts = [part for part in relative.split("/") if part]
    dirs = parts[:-1]
    if layout == "legacy" or not dirs:
        if layout == "new" and not dirs:
            return None, Attribution.UNKNOWN
        return None, Attribution.OMITTED
    index = region_depth - 1
    if index >= len(dirs):
        return None, Attribution.OMITTED if layout == "auto" else Attribution.UNKNOWN
    candidate = dirs[index]
    if candidate == global_region:
        return global_region, Attribution.GLOBAL
    if regions is not None and candidate not in regions:
        return candidate, Attribution.UNKNOWN
    return candidate, Attribution.REGION


def _merge_within_expansion(facts):
    """Merge only facts whose receipt-scoped identity is identical."""
    by_key = {}
    order = []
    for fact in facts:
        if fact.key not in by_key:
            by_key[fact.key] = fact
            order.append(fact.key)
        else:
            by_key[fact.key] = _replace_fact(
                by_key[fact.key],
                sources=tuple(_unique(by_key[fact.key].sources + fact.sources)),
            )
    return [by_key[key] for key in order]


def _merge_facts(old, new):
    facts = list(old)
    indexes = {fact.key: i for i, fact in enumerate(facts)}
    for fact in new:
        index = indexes.get(fact.key)
        if index is None:
            indexes[fact.key] = len(facts)
            facts.append(fact)
            continue
        existing = facts[index]
        if existing.status == PENDING and fact.status == ARCHIVED:
            facts[index] = _replace_fact(
                fact,
                sources=tuple(_unique(existing.sources + fact.sources)),
                corrected_from=existing.corrected_from,
            )
        else:
            facts[index] = _replace_fact(
                existing,
                sources=tuple(_unique(existing.sources + fact.sources)),
            )
    return facts


def _merge_quarantine(old, new):
    out = list(old)
    seen = {entry.path for entry in out}
    for entry in new:
        if entry.path not in seen:
            out.append(entry)
            seen.add(entry.path)
    return out


def _target_index(facts, target):
    if isinstance(target, FactEntry):
        for i, fact in enumerate(facts):
            if fact == target:
                return i
        raise KeyError(target)
    if not isinstance(target, str):
        raise TypeError("correction target must be a path or identity string")
    # A path is always authoritative.  An identity is only accepted when it
    # names exactly one fact; otherwise the caller must use a receipt-qualified
    # identity or a path.
    for i, fact in enumerate(facts):
        if target in fact.sources or target == fact.path:
            return i
    for i, fact in enumerate(facts):
        if target == f"{fact.receipt}:{fact.identity}":
            return i
    matches = [i for i, fact in enumerate(facts) if target == fact.identity]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ManifestError(
            f"correction target {target!r} is ambiguous; use receipt:identity"
        )
    raise KeyError(target)


def _replace_fact(fact, **changes):
    params = {
        "path": fact.path,
        "sources": fact.sources,
        "original": fact.original,
        "revision": fact.revision,
        "region": fact.region,
        "attribution": fact.attribution,
        "receipt": fact.receipt,
        "credential": fact.credential,
        "status": fact.status,
        "corrected_from": fact.corrected_from,
    }
    params.update(changes)
    return FactEntry(**params)


def _credential_from_book(fact, book, *, source):
    line = None
    by_path = book.by_path(fact.path)
    if by_path:
        line = by_path[0]
    elif fact.receipt is not None:
        lines = book.lookup(fact.receipt, fact.original, fact.revision)
        line = lines[0] if lines else None
    if line is None:
        return Credential(
            receipt=fact.receipt,
            source=source,
            path=fact.path,
            region=fact.region,
        )
    return Credential(
        receipt=line.receipt,
        source=source,
        path=line.path,
        region=line.region,
    )


def _partition_name(name):
    if name in (ARCHIVED, "archived", "warehouse", "committed"):
        return ARCHIVED
    if name in (PENDING, "pending", "quarantine", "verification"):
        return PENDING
    return name


def _path_match_keys(path, *, root=None, fs=None):
    """Equivalent absolute and root-relative spellings of one physical path."""
    path = stringify_path(path).replace("\\", "/")
    keys = {path, path.strip("/")}
    protocol, bare = split_protocol(path)
    if protocol:
        keys.add(bare)
        keys.add(bare.strip("/"))
    if fs is not None and hasattr(fs, "_strip_protocol"):
        try:
            stripped = fs._strip_protocol(path)
            keys.add(stripped)
            keys.add(stripped.strip("/"))
        except Exception:
            pass
    return {key for key in keys if key}


def _join(root, relative):
    if not root:
        return "/" + relative
    return root.rstrip("/") + "/" + relative


def _ensure_parent(fs, path):
    parent = posixpath.dirname(path.rstrip("/"))
    if parent and not fs.exists(parent):
        fs.mkdir(parent, create_parents=True)


def _unique(values):
    out = []
    for value in values:
        if value not in out:
            out.append(value)
    return out


def _now():
    return datetime.now(UTC).isoformat()
