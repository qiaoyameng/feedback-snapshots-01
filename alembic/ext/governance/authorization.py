"""Versioned, immutable authorization grants.

A grant is the approval record that says which team may govern which
database namespaces.  Grants are immutable and versioned: once
version *n* of a grant has been used to produce a report, that exact
record stays readable forever, even after version *n + 1* is approved.

The registry deliberately stores whole grant objects rather than
mutating a single row, so an old report can always be replayed against
the authorization that was in force when it was written.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Mapping

from .errors import InvalidAuthorizationError
from .errors import UnknownGrantError

#: Sentinel used inside canonical JSON for the default namespace,
#: which ``None`` represents elsewhere in the API.
_DEFAULT_NAMESPACE = "\x00default"


def _canonical(value: object) -> object:
    if value is None:
        return _DEFAULT_NAMESPACE
    if isinstance(value, dict):
        return {
            str(key): _canonical(item)
            for key, item in sorted(value.items(), key=lambda kv: str(kv[0]))
        }
    if isinstance(value, (list, tuple, frozenset, set)):
        return [_canonical(item) for item in sorted(value, key=repr)]
    return value


def canonical_json(payload: Mapping[str, object] | object) -> str:
    """Render a payload as stable text suitable for hashing."""

    return json.dumps(
        _canonical(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def digest(payload: object) -> str:
    """Return the SHA-256 digest of a canonicalized payload."""

    return hashlib.sha256(
        canonical_json(payload).encode("utf-8")
    ).hexdigest()


@dataclass(frozen=True)
class AuthorizationScope:
    """The set of namespaces one team is allowed to govern.

    :param owner: the team that owns the scope, used for attribution.
    :param namespaces: namespace names; ``None`` marks the database's
     default namespace.
    """

    owner: str
    namespaces: frozenset[str | None]

    def __post_init__(self) -> None:
        if not self.owner or not isinstance(self.owner, str):
            raise InvalidAuthorizationError(
                "scope owner must be a non-empty string"
            )
        if not self.namespaces:
            raise InvalidAuthorizationError(
                "scope must name at least one namespace"
            )
        for namespace in self.namespaces:
            if namespace is not None and (
                not isinstance(namespace, str) or not namespace
            ):
                raise InvalidAuthorizationError(
                    "namespace names must be non-empty strings or None"
                )

    def covers_namespace(self, schema: str | None) -> bool:
        return schema in self.namespaces

    def as_dict(self) -> dict[str, object]:
        return {
            "owner": self.owner,
            "namespaces": sorted(
                self.namespaces,
                key=lambda item: item if item is not None else "",
            ),
        }


@dataclass(frozen=True)
class Grant:
    """One immutable, versioned approval record."""

    grant_id: str
    version: int
    scope: AuthorizationScope
    issued_at: str

    def __post_init__(self) -> None:
        if not self.grant_id:
            raise InvalidAuthorizationError(
                "grant_id must be a non-empty string"
            )
        if not isinstance(self.version, int) or self.version < 1:
            raise InvalidAuthorizationError(
                "grant version must be a positive integer, "
                f"got {self.version!r}"
            )
        if not self.issued_at:
            raise InvalidAuthorizationError(
                "issued_at must be a non-empty string"
            )

    @property
    def digest(self) -> str:
        """Content digest; changes if and only if the grant content changes."""

        return digest(
            {
                "grant_id": self.grant_id,
                "version": self.version,
                "issued_at": self.issued_at,
                "scope": self.scope.as_dict(),
            }
        )

    def covers_namespace(self, schema: str | None) -> bool:
        return self.scope.covers_namespace(schema)

    def as_dict(self) -> dict[str, object]:
        return {
            "grant_id": self.grant_id,
            "version": self.version,
            "issued_at": self.issued_at,
            "scope": self.scope.as_dict(),
            "digest": self.digest,
        }


@dataclass(frozen=True)
class AuthorizationPin:
    """A pointer to the exact grant version a report was produced under."""

    grant_id: str
    version: int
    digest: str

    @classmethod
    def for_grant(cls, grant: Grant) -> AuthorizationPin:
        return cls(grant.grant_id, grant.version, grant.digest)


class AuthorizationRegistry:
    """Holds every registered version of every grant.

    Registries are append-only.  Re-registering the same grant id and
    version with identical content is allowed (it makes configuration
    loading idempotent); registering conflicting content or skipping a
    version raises :class:`InvalidAuthorizationError`.
    """

    def __init__(self) -> None:
        self._grants: dict[str, dict[int, Grant]] = {}
        self._frozen = False

    def freeze(self) -> AuthorizationRegistry:
        """Mark the registry as closed for further registration."""

        self._frozen = True
        return self

    @property
    def frozen(self) -> bool:
        return self._frozen

    def register_grant(self, grant: Grant) -> None:
        if self._frozen:
            raise InvalidAuthorizationError(
                f"registry is frozen; cannot register {grant.grant_id} "
                f"version {grant.version}"
            )
        versions = self._grants.setdefault(grant.grant_id, {})
        existing = versions.get(grant.version)
        if existing is not None:
            if existing.digest != grant.digest:
                raise InvalidAuthorizationError(
                    f"conflicting re-registration of {grant.grant_id} "
                    f"version {grant.version}"
                )
            return

        if versions:
            expected = max(versions) + 1
            if grant.version != expected:
                raise InvalidAuthorizationError(
                    f"{grant.grant_id}: expected next version {expected}, "
                    f"got {grant.version}"
                )
        elif grant.version != 1:
            raise InvalidAuthorizationError(
                f"{grant.grant_id}: first version must be 1, "
                f"got {grant.version}"
            )
        versions[grant.version] = grant

    def grant_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._grants))

    def versions(self, grant_id: str) -> tuple[int, ...]:
        if grant_id not in self._grants:
            raise UnknownGrantError(f"unknown grant id {grant_id!r}")
        return tuple(sorted(self._grants[grant_id]))

    def latest_version(self, grant_id: str) -> int:
        return self.versions(grant_id)[-1]

    def get_grant(self, grant_id: str, version: int) -> Grant:
        try:
            return self._grants[grant_id][version]
        except KeyError:
            raise UnknownGrantError(
                f"unknown grant {grant_id!r} version {version}"
            ) from None

    def resolve(self, pin: AuthorizationPin) -> Grant:
        """Return the grant for a pin and verify its content digest."""

        grant = self.get_grant(pin.grant_id, pin.version)
        if grant.digest != pin.digest:
            raise InvalidAuthorizationError(
                f"digest mismatch for {pin.grant_id} version {pin.version}: "
                f"report pinned {pin.digest[:12]}, registry holds "
                f"{grant.digest[:12]}"
            )
        return grant
