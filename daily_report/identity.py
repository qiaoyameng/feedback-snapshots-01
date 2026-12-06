"""Reference identity: project + category (branch/tag) + full name.

A branch and a tag that share a name are *different references* and always
get separate observation rows.  The full name is preserved verbatim, so
names containing ``/`` (for example ``feature/login``) are not truncated.
"""

from __future__ import annotations

from dataclasses import dataclass

BRANCH = "branch"
TAG = "tag"
REF_KINDS: tuple[str, ...] = (BRANCH, TAG)

#: Statuses used for a reference scan inside one round.
STATUS_COMPLETE = "complete"
STATUS_PARTIAL = "partial"
STATUS_DELETED = "deleted_confirmed"
STATUS_UNOBSERVED = "unobserved"
STATUS_ERROR = "error"

#: Observation kinds recorded in the ordered observation log.
OBS_REF_LIST = "ref_list"
OBS_REF_RESOLVE = "ref_resolve"
OBS_COMMITS_PAGE = "commits_page"
OBS_HEAD_RECHECK = "head_recheck"
OBS_DELETION_CHECK = "deletion_check"
OBS_SCAN_RESUME = "scan_resume"


@dataclass(frozen=True, slots=True)
class RefKey:
    """Canonical identity of a single GitLab reference."""

    project_key: str
    kind: str
    name: str
    project_id: str | None = None
    project_path: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in REF_KINDS:
            raise ValueError(f"unknown ref kind: {self.kind!r}")
        if not self.name:
            raise ValueError("ref full name must not be empty")
        if not self.project_key:
            raise ValueError("project_key must not be empty")

    @property
    def storage_key(self) -> tuple[str, str, str]:
        return (self.project_key, self.kind, self.name)

    @property
    def row_id(self) -> str:
        """Composite string used in logs and CSV/JSON output."""
        return f"{self.project_key}/{self.kind}/{self.name}"

    @property
    def source_label(self) -> str:
        """Human/CSV-friendly provenance label, e.g. ``branch:release``."""
        return f"{self.kind}:{self.name}"

    def to_dict(self) -> dict[str, object]:
        return {
            "project_key": self.project_key,
            "project_id": self.project_id,
            "project_path": self.project_path,
            "kind": self.kind,
            "name": self.name,
            "ref_key": self.row_id,
            "label": self.source_label,
        }


def parse_ref_spec(spec: str, default_project_key: str = "?") -> RefKey:
    """Parse a CLI ref specification such as ``branch:release`` or ``tag:v1.0``.

    The category prefix is mandatory so that a same-named branch and tag can
    be addressed unambiguously.  The name may itself contain ``:`` or ``/``.
    """
    text = spec.strip()
    for kind in REF_KINDS:
        prefix = f"{kind}:"
        if text.startswith(prefix):
            name = text[len(prefix):]
            return RefKey(project_key=default_project_key, kind=kind, name=name)
    raise ValueError(
        f"invalid ref spec {spec!r}; expected 'branch:<full-name>' or "
        f"'tag:<full-name>'"
    )
