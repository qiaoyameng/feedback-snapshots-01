"""Incremental merge for project-issue daily reports.

A daily report is built by replaying a stream of issue observations. Each
observation is a real :class:`~gitlab.base.RESTObject` produced by python-gitlab,
either from the global issue list (``gl.issues``) or from a project-scoped
manager (``project.issues``).

Two pieces of information must be kept apart instead of being flattened into a
single dictionary:

* The raw server payload (``obj._attrs`` / :meth:`RESTObject.asdict` without
  parent attrs) only contains what the server explicitly sent for this
  observation.
* The owning manager's ``parent_attrs`` is contextual attribution inferred from
  the endpoint the object was fetched through (e.g. the ``project_id`` of a
  ``ProjectIssueManager``). It is a hint, never an explicit server value.

Merging them up front (as :attr:`RESTObject.attributes` /
``asdict(with_parent_attrs=True)`` does) hides the difference between a value
the server asserted and a value we filled in from the manager. This module keeps
the two separate so that:

* a label field that is simply absent means "no label update this observation",
  while an explicit empty list clears the labels;
* a server-provided ``project_id`` that contradicts the owning manager is
  quarantined instead of being silently overwritten by manager context;
* a quarantined observation never contributes context that would mask the
  conflict, and the last explicit label observation always wins on replay.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from gitlab.base import RESTObject
from gitlab.v4.objects.issues import Issue

if TYPE_CHECKING:
    from gitlab.base import RESTManager

__all__ = [
    "Observation",
    "ProjectConflict",
    "ReportRow",
    "IssueDailyReport",
    "LABELS",
    "PROJECT_ID",
    "UPDATED_AT",
]

LABELS = "labels"
PROJECT_ID = "project_id"
UPDATED_AT = "updated_at"


def _manager_project_id(manager: RESTManager[Any]) -> int | None:
    """Return the project id implied by the owning manager, if any.

    A global manager (no parent) carries no project attribution, while a
    project-scoped manager exposes it through ``parent_attrs``. The value is
    stored as a string by python-gitlab and normalized here for comparison.
    """
    parent_attrs = manager.parent_attrs or {}
    raw = parent_attrs.get(PROJECT_ID)
    if raw is None:
        return None
    return int(raw)


def _coerce_project_id(value: Any) -> int | None:
    if value is None:
        return None
    return int(value)


@dataclass(frozen=True)
class Observation:
    """A single issue observation, keeping raw payload and manager context apart.

    Attributes:
        key: ``(project_id, iid)`` identity used to group observations.
        iid: issue iid inside the project.
        updated_at: raw observation timestamp as sent by the server.
        raw: the raw server payload (``obj.asdict()`` without parent attrs);
            only keys present here were explicitly provided by the server.
        explicit: payload keys the server sent explicitly.
        labels: the explicit label value, or ``None`` when the field is absent.
        explicit_project_id: project id asserted by the server, if any.
        manager_project_id: project id inferred from the owning manager.
        source_manager: class name of the manager that produced the object.
        source_kind: ``global`` or ``project``.
        asdict_plain: ``obj.asdict()`` (raw payload only).
        asdict_with_parent: ``obj.asdict(with_parent_attrs=True)``.
    """

    key: tuple[int, int]
    iid: int
    updated_at: str
    raw: dict[str, Any]
    explicit: frozenset[str]
    labels: list[str] | None
    explicit_project_id: int | None
    manager_project_id: int | None
    source_manager: str
    source_kind: str
    asdict_plain: dict[str, Any]
    asdict_with_parent: dict[str, Any]

    @classmethod
    def from_object(cls, obj: RESTObject) -> Observation:
        manager = obj.manager
        manager_project_id = _manager_project_id(manager)

        # Raw payload only: what the server explicitly sent for this object.
        raw = obj.asdict()
        explicit = frozenset(raw)

        explicit_project_id = _coerce_project_id(raw.get(PROJECT_ID))

        # Presence, not truthiness: an absent key means "no label update",
        # while an explicit empty list means "clear the labels".
        labels = list(raw[LABELS]) if LABELS in raw else None

        iid = int(raw["iid"])

        # Attribution: trust an explicit server project id, otherwise fall back
        # to the owning manager's context. Global objects have no manager hint.
        project_id = (
            explicit_project_id
            if explicit_project_id is not None
            else manager_project_id
        )
        if project_id is None:
            raise ValueError(
                f"issue iid={iid} has no project attribution: neither the server "
                "payload nor the owning manager provides a project_id"
            )

        source_kind = "global" if isinstance(obj, Issue) else "project"

        return cls(
            key=(project_id, iid),
            iid=iid,
            updated_at=str(raw[UPDATED_AT]),
            raw=raw,
            explicit=explicit,
            labels=labels,
            explicit_project_id=explicit_project_id,
            manager_project_id=manager_project_id,
            source_manager=type(manager).__name__,
            source_kind=source_kind,
            asdict_plain=obj.asdict(),
            asdict_with_parent=obj.asdict(with_parent_attrs=True),
        )

    @property
    def has_label_update(self) -> bool:
        """True only when the server explicitly provided a label value."""
        return LABELS in self.explicit

    @property
    def has_conflict(self) -> bool:
        """True when a server project id contradicts the manager context."""
        return (
            self.explicit_project_id is not None
            and self.manager_project_id is not None
            and self.explicit_project_id != self.manager_project_id
        )


@dataclass(frozen=True)
class ProjectConflict:
    """A quarantined observation whose server/manager attribution disagree."""

    observation: Observation
    expected_project_id: int
    explicit_project_id: int

    @property
    def key(self) -> tuple[int, int]:
        return self.observation.key


@dataclass
class ReportRow:
    """The confirmed, merged state of one issue in the report.

    ``labels`` stays ``None`` until a confirmed observation explicitly provides
    a label value, so an observation that omits labels can never be confused
    with one that explicitly clears them.
    """

    key: tuple[int, int]
    project_id: int
    iid: int
    updated_at: str
    labels: list[str] | None = None
    changed_fields: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "project_id": self.project_id,
            "iid": self.iid,
            "labels": None if self.labels is None else list(self.labels),
            "updated_at": self.updated_at,
            "changed_fields": list(self.changed_fields),
            "sources": list(self.sources),
        }


class IssueDailyReport:
    """Merge issue observations incrementally into a confirmed daily report.

    Observations are replayed in arrival order. For a given ``(project_id, iid)``
    the most recent observation (by ``updated_at``) supplies the canonical
    timestamp, while label changes are tracked separately: an observation that
    does not mention labels never fabricates a label change column and never
    overwrites previously confirmed labels.

    Conflicting observations (explicit server ``project_id`` disagreeing with
    the owning manager) are quarantined: they never update the confirmed rows
    and never contribute context that could mask the conflict.
    """

    def __init__(self) -> None:
        self._rows: dict[tuple[int, int], ReportRow] = {}
        self._order: list[tuple[int, int]] = []
        self._quarantine: list[ProjectConflict] = []
        self._observations: list[Observation] = []

    def add(self, obj: RESTObject) -> Observation:
        observation = Observation.from_object(obj)
        self._observations.append(observation)

        if observation.has_conflict:
            # Isolate before any merge: manager context must not mask this.
            manager_project_id = observation.manager_project_id
            explicit_project_id = observation.explicit_project_id
            assert manager_project_id is not None
            assert explicit_project_id is not None
            self._quarantine.append(
                ProjectConflict(
                    observation=observation,
                    expected_project_id=manager_project_id,
                    explicit_project_id=explicit_project_id,
                )
            )
            return observation

        self._merge(observation)
        return observation

    def _merge(self, observation: Observation) -> None:
        key = observation.key
        row = self._rows.get(key)

        if row is None:
            # First confirmed observation seeds the row. A labels change column
            # exists only if the server actually provided a label value.
            row = ReportRow(
                key=key,
                project_id=key[0],
                iid=observation.iid,
                updated_at=observation.updated_at,
                labels=(
                    list(observation.labels)
                    if observation.has_label_update
                    else None
                ),
                changed_fields=[LABELS] if observation.has_label_update else [],
                sources=[observation.source_manager],
            )
            self._rows[key] = row
            self._order.append(key)
            return

        row.sources.append(observation.source_manager)

        is_current = observation.updated_at >= row.updated_at
        if is_current:
            row.updated_at = observation.updated_at

        # Only an explicitly provided label value from a current-or-newer
        # observation may mutate the field or add a labels change column. An
        # absent label leaves prior labels and produces no change entry, and an
        # older explicit record cannot roll back a newer state.
        if is_current and observation.has_label_update:
            assert observation.labels is not None
            row.labels = list(observation.labels)
            if LABELS not in row.changed_fields:
                row.changed_fields.append(LABELS)

    @property
    def rows(self) -> list[ReportRow]:
        return [self._rows[key] for key in self._order]

    @property
    def quarantine(self) -> list[ProjectConflict]:
        return list(self._quarantine)

    @property
    def observations(self) -> list[Observation]:
        return list(self._observations)

    def row(self, key: tuple[int, int]) -> ReportRow:
        return self._rows[key]

    def replay(self, objects: list[RESTObject]) -> IssueDailyReport:
        """Build a fresh report by replaying the given objects from scratch."""
        report = IssueDailyReport()
        for obj in objects:
            report.add(obj)
        return report
