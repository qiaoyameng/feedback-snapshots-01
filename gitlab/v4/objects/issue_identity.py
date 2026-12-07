"""Identity reconciliation for project issues.

An issue has two identities:

* a **global identity**, GitLab's project-independent ``id``. It is the same
  before and after an issue is moved to another project and it is the stable
  foreign key used for cross-project bookkeeping.
* a **project-local identity**, the ``(project_id, iid)`` pair. ``iid`` is
  only unique inside a project, so two projects can both have a ``#3``.

This module connects the two. A registry keeps the canonical global identity
of every known local reference, follows recorded migrations in both
directions, and keeps archived references resolvable even when late material
mentions an old number again.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator

__all__ = [
    "IssueRef",
    "IssueAssociation",
    "IssueIdentityRegistry",
]


def _as_issue_ref(ref: Any) -> "IssueRef":
    """Normalize a reference to an :class:`IssueRef`.

    Accepts an ``IssueRef``, a ``(project_id, iid)`` pair, or a
    :class:`~gitlab.v4.objects.ProjectIssue`-like object.
    """
    if isinstance(ref, IssueRef):
        return ref
    if isinstance(ref, tuple) and len(ref) == 2:
        return IssueRef(project_id=int(ref[0]), iid=int(ref[1]))
    project_id = getattr(ref, "project_id", None)
    iid = getattr(ref, "iid", None)
    if project_id is None or iid is None:
        raise TypeError(f"Cannot build an issue reference from {ref!r}")
    return IssueRef(project_id=int(project_id), iid=int(iid))


def _as_global_id(value: Any) -> int | None:
    if value is None:
        return None
    issue_id = getattr(value, "issue_id", None)
    if issue_id is None:
        issue_id = getattr(value, "id", value)
    if issue_id is None:
        return None
    return int(issue_id)


@dataclass(frozen=True, order=True)
class IssueRef:
    """A project-local issue reference."""

    project_id: int
    iid: int

    def __str__(self) -> str:
        return f"{self.project_id}#{self.iid}"


@dataclass(frozen=True)
class IssueAssociation:
    """A relationship recorded between two project-local references.

    ``kind`` is ``"migration"`` for an issue that was moved and re-numbered,
    ``"alias"`` for an archived reference that still belongs to the same
    issue, and ``"link_correction"`` for a stale link that was corrected.
    """

    kind: str
    source: IssueRef
    target: IssueRef
    global_id: int | None = None
    confirmed: bool = True
    note: str | None = None

    def __str__(self) -> str:
        return f"{self.kind}: {self.source} -> {self.target}"


@dataclass
class IssueIdentity:
    """The reconciled identity of a single real issue."""

    global_id: int
    canonical: IssueRef
    references: list[IssueRef] = field(default_factory=list)
    archived: list[IssueRef] = field(default_factory=list)
    external: list[IssueRef] = field(default_factory=list)
    associations: list[IssueAssociation] = field(default_factory=list)

    @property
    def foreign_key(self) -> int:
        return self.global_id

    def asdict(self) -> dict[str, Any]:
        return {
            "global_id": self.global_id,
            "canonical": str(self.canonical),
            "references": [str(ref) for ref in self.references],
            "archived": [str(ref) for ref in self.archived],
            "external": [str(ref) for ref in self.external],
            "associations": [str(item) for item in self.associations],
        }


class IssueIdentityRegistry:
    """Reconcile global and project-local identities of project issues.

    The registry is deliberately in-memory and caller-driven: callers feed it
    the issue objects they actually observed (typically ``ProjectIssue``
    instances) and the migrations, archived references and link corrections
    that were recorded elsewhere.
    """

    def __init__(self) -> None:
        self._global_id_by_ref: dict[IssueRef, int] = {}
        self._refs_by_global_id: dict[int, list[IssueRef]] = {}
        self._canonical_by_global_id: dict[int, IssueRef] = {}
        self._archived: set[IssueRef] = set()
        self._associations: list[IssueAssociation] = []
        self._migrations: dict[IssueRef, IssueRef] = {}
        self._reverse_migrations: dict[IssueRef, IssueRef] = {}
        self._pending: list[IssueAssociation] = []

    # -- registration -----------------------------------------------------

    def register(
        self,
        issue: Any,
        *,
        global_id: int | None = None,
        archived: bool = False,
    ) -> IssueRef:
        """Register one observed local reference and its global identity."""
        ref = _as_issue_ref(issue)
        issue_global_id = global_id if global_id is not None else _as_global_id(issue)
        if issue_global_id is None:
            raise ValueError(f"No global issue id available for {ref}")
        issue_global_id = int(issue_global_id)

        known = self._global_id_by_ref.get(ref)
        if known is not None and known != issue_global_id:
            # A late record must not silently replace an archived identity.
            pending = IssueAssociation(
                kind="alias",
                source=ref,
                target=self._canonical_by_global_id.get(known, ref),
                global_id=known,
                confirmed=False,
                note=f"late record claimed global id {issue_global_id}",
            )
            self._pending.append(pending)
            return ref
        if known is None:
            self._global_id_by_ref[ref] = issue_global_id
            self._refs_by_global_id.setdefault(issue_global_id, []).append(ref)
            self._canonical_by_global_id.setdefault(issue_global_id, ref)
        if archived:
            self._archived.add(ref)
        return ref

    def register_issue(self, issue: Any, *, global_id: int | None = None) -> IssueRef:
        """Register a :class:`~gitlab.v4.objects.ProjectIssue` instance."""
        return self.register(issue, global_id=global_id)

    # -- relationships ----------------------------------------------------

    def record_migration(
        self,
        source: Any,
        target: Any,
        *,
        global_id: int | None = None,
        confirmed: bool = True,
    ) -> IssueAssociation:
        """Record that ``source`` was moved and re-numbered as ``target``."""
        source_ref = _as_issue_ref(source)
        target_ref = _as_issue_ref(target)
        issue_global_id = global_id
        if issue_global_id is None:
            issue_global_id = self._global_id_by_ref.get(source_ref)
        if issue_global_id is None:
            issue_global_id = self._global_id_by_ref.get(target_ref)
        if issue_global_id is None:
            issue_global_id = _as_global_id(source) or _as_global_id(target)

        association = IssueAssociation(
            kind="migration",
            source=source_ref,
            target=target_ref,
            global_id=issue_global_id,
            confirmed=confirmed,
        )
        self._associations.append(association)

        if not confirmed:
            self._pending.append(association)
            return association

        if issue_global_id is not None:
            self.register(source_ref, global_id=issue_global_id, archived=True)
            self.register(target_ref, global_id=issue_global_id)
            self._canonical_by_global_id[issue_global_id] = target_ref

        self._migrations[source_ref] = target_ref
        self._reverse_migrations[target_ref] = source_ref
        return association

    def record_alias(
        self,
        ref: Any,
        *,
        global_id: int | None = None,
        confirmed: bool = True,
        note: str | None = None,
    ) -> IssueAssociation:
        """Keep an archived local reference attached to its issue."""
        ref = _as_issue_ref(ref)
        if global_id is None:
            global_id = self._global_id_by_ref.get(ref)
        association = IssueAssociation(
            kind="alias",
            source=ref,
            target=self.canonical_ref(global_id) if global_id is not None else ref,
            global_id=global_id,
            confirmed=confirmed,
            note=note,
        )
        if confirmed:
            if global_id is None:
                raise ValueError(f"No global issue id available for {ref}")
            self.register(ref, global_id=global_id, archived=True)
        else:
            self._pending.append(association)
        self._associations.append(association)
        return association

    def record_link_correction(
        self,
        stale: Any,
        corrected: Any,
        *,
        global_id: int | None = None,
        confirmed: bool = True,
    ) -> IssueAssociation:
        """Record that an old link pointed at the wrong reference."""
        stale_ref = _as_issue_ref(stale)
        corrected_ref = _as_issue_ref(corrected)
        if global_id is None:
            global_id = self._global_id_by_ref.get(corrected_ref)
        association = IssueAssociation(
            kind="link_correction",
            source=stale_ref,
            target=corrected_ref,
            global_id=global_id,
            confirmed=confirmed,
        )
        if confirmed:
            if global_id is None:
                raise ValueError(f"No global issue id available for {corrected_ref}")
            # The corrected link proves the two references name the same issue,
            # but the corrected reference keeps its own place in its project.
            if self._global_id_by_ref.get(stale_ref) is None:
                self.register(stale_ref, global_id=global_id, archived=True)
            if self._global_id_by_ref.get(corrected_ref) is None:
                self.register(corrected_ref, global_id=global_id)
        else:
            if association not in self._pending:
                self._pending.append(association)
        self._associations.append(association)
        return association

    def mark_pending(self, association: IssueAssociation) -> None:
        """Flag an association that still needs confirmation."""
        if association not in self._pending:
            self._pending.append(association)
        self._associations.append(association)

    # -- resolution -------------------------------------------------------

    def global_id_for(self, ref: Any) -> int | None:
        return self._global_id_by_ref.get(_as_issue_ref(ref))

    def canonical_ref(self, global_id: int) -> IssueRef | None:
        return self._canonical_by_global_id.get(int(global_id))

    def resolve(self, ref: Any) -> IssueRef:
        """Resolve a local reference to the canonical reference of the issue."""
        ref = _as_issue_ref(ref)
        global_id = self._global_id_by_ref.get(ref)
        if global_id is not None and global_id in self._canonical_by_global_id:
            return self._canonical_by_global_id[global_id]
        target = self._migrations.get(ref)
        if target is not None:
            return self.resolve(target)
        return ref

    def resolve_number(self, iid: int, *, project_id: int) -> IssueRef:
        """Resolve a bare number using the project scope of the event.

        The number is interpreted in the project that recorded the event,
        never in an unrelated project. An archived reference keeps its old
        project scope.
        """
        return self.resolve(IssueRef(project_id=int(project_id), iid=int(iid)))

    def resolve_reference(
        self, text: str | int, *, project_id: int | None = None
    ) -> IssueRef:
        """Resolve ``"#3"``, ``"3"`` or ``"project#3"`` to a local reference."""
        raw = str(text).strip()
        if "#" in raw:
            scope, _, number = raw.partition("#")
            if scope:
                return self.resolve(IssueRef(project_id=int(scope), iid=int(number)))
            if project_id is None:
                raise ValueError(f"No project scope for reference {text!r}")
            return self.resolve_number(int(number), project_id=project_id)
        if project_id is None:
            raise ValueError(f"No project scope for reference {text!r}")
        return self.resolve_number(int(raw), project_id=project_id)

    def migrated_from(self, ref: Any) -> IssueRef | None:
        """Return the archived source reference, if ``ref`` is a migrated target."""
        return self._reverse_migrations.get(_as_issue_ref(ref))

    # -- reporting --------------------------------------------------------

    def pending(self) -> list[IssueAssociation]:
        return list(self._pending)

    def associations(self) -> list[IssueAssociation]:
        return list(self._associations)

    def _identities(self) -> Iterator[IssueIdentity]:
        for global_id in sorted(self._refs_by_global_id):
            refs = list(self._refs_by_global_id[global_id])
            canonical = self._canonical_by_global_id.get(global_id, refs[0])
            archived = [ref for ref in refs if ref in self._archived]
            external = [
                ref
                for ref in refs
                if ref != canonical
                and self._global_id_by_ref.get(ref) == global_id
                and ref not in archived
            ]
            associations = [
                item
                for item in self._associations
                if item.global_id == global_id and item.confirmed
            ]
            yield IssueIdentity(
                global_id=global_id,
                canonical=canonical,
                references=refs,
                archived=archived,
                external=external,
                associations=associations,
            )

    def global_issues(self) -> list[IssueIdentity]:
        """Return one entry per real issue, keyed by the stable global id."""
        return list(self._identities())

    def project_issues(self, project_id: int) -> list[IssueIdentity]:
        """Return the identities that have a reference inside ``project_id``."""
        project_id = int(project_id)
        return [
            identity
            for identity in self._identities()
            if any(ref.project_id == project_id for ref in identity.references)
        ]

    def refs_for_project(self, project_id: int) -> list[IssueRef]:
        project_id = int(project_id)
        return sorted(
            ref for ref in self._global_id_by_ref if ref.project_id == project_id
        )

    def stats(self) -> dict[str, Any]:
        """Return the checks requested for the reconciliation report."""
        identities = list(self._identities())
        seen_global_ids = {identity.global_id for identity in identities}
        return {
            "primary_records": len(identities),
            "stable_foreign_keys": len(seen_global_ids) == len(identities),
            "foreign_keys": sorted(seen_global_ids),
            "pending_associations": len(self._pending),
            "migrations": sum(
                1 for item in self._associations if item.kind == "migration"
            ),
            "same_number_issues": self._same_number_issues(identities),
        }

    @staticmethod
    def _same_number_issues(
        identities: Iterable[IssueIdentity],
    ) -> list[dict[str, Any]]:
        by_iid: dict[int, list[IssueIdentity]] = {}
        for identity in identities:
            for ref in identity.references:
                by_iid.setdefault(ref.iid, []).append(identity)
        result: list[dict[str, Any]] = []
        for iid, matches in sorted(by_iid.items()):
            unique = {identity.global_id: identity for identity in matches}
            if len(unique) < 2:
                continue
            result.append(
                {
                    "iid": iid,
                    "global_ids": sorted(unique),
                    "projects": sorted(
                        {
                            ref.project_id
                            for identity in unique.values()
                            for ref in identity.references
                            if ref.iid == iid
                        }
                    ),
                }
            )
        return result

    def report(self) -> dict[str, Any]:
        """Build the global list plus one list per project and the checks."""
        identities = list(self._identities())
        projects = sorted({ref.project_id for ref in self._global_id_by_ref})
        project_lists = {}
        for project_id in projects:
            project_lists[str(project_id)] = [
                identity.asdict()
                for identity in identities
                if identity.canonical.project_id == project_id
                or any(
                    ref.project_id == project_id
                    for ref in identity.references
                    if ref not in identity.external
                )
            ]
        return {
            "global": [identity.asdict() for identity in identities],
            "projects": project_lists,
            "pending": [
                {
                    "kind": item.kind,
                    "source": str(item.source),
                    "target": str(item.target),
                    "global_id": item.global_id,
                    "note": item.note,
                }
                for item in self._pending
            ],
            "checks": self.stats(),
        }
