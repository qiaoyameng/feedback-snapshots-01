"""Sealed authorization grants that arrive independently of decisions.

A grant is issued once and travels as an opaque HMAC token. The service never
trusts a caller's claimed permissions: it re-opens the token against the
registry, checks revocation/expiry/scope and only then proceeds. Read-only
grants can observe but can never change the finished order.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from dataclasses import dataclass

from reconcile.errors import AuthorizationError

READ_ONLY = "read_only"
WRITE = "write"
_MODES = frozenset({READ_ONLY, WRITE})


@dataclass(frozen=True)
class AuthGrant:
    grant_id: str
    order_id: str
    mode: str
    issued_at: float
    expires_at: float
    allowed_item_ids: frozenset[str] | None  # None means every line of the order


class AuthorizationRegistry:
    """Issues, seals and verifies grants; revocation is immediate."""

    def __init__(self, secret: bytes, *, clock=time.time) -> None:
        self._secret = secret
        self._clock = clock
        self._grants: dict[str, AuthGrant] = {}
        self._revoked: set[str] = set()

    def issue(
        self,
        grant_id: str,
        order_id: str,
        mode: str,
        ttl_seconds: float,
        allowed_item_ids: frozenset[str] | None = None,
    ) -> str:
        if mode not in _MODES:
            raise ValueError(f"unknown grant mode {mode!r}")
        now = self._clock()
        grant = AuthGrant(
            grant_id=grant_id,
            order_id=order_id,
            mode=mode,
            issued_at=now,
            expires_at=now + ttl_seconds,
            allowed_item_ids=allowed_item_ids,
        )
        self._grants[grant_id] = grant
        return self._seal(grant)

    def revoke(self, grant_id: str) -> None:
        if grant_id not in self._grants:
            raise KeyError(grant_id)
        self._revoked.add(grant_id)

    def verify(self, token: str) -> AuthGrant:
        grant_id, _, signature = token.partition(".")
        grant = self._grants.get(grant_id)
        if grant is None or not signature:
            raise AuthorizationError("unknown grant token")
        expected = self._signature(grant)
        if not hmac.compare_digest(signature, expected):
            raise AuthorizationError("grant token seal is invalid")
        if grant_id in self._revoked:
            raise AuthorizationError(f"grant {grant_id} has been revoked")
        now = self._clock()
        if not grant.issued_at <= now < grant.expires_at:
            raise AuthorizationError(f"grant {grant_id} is not currently valid")
        return grant

    def authorize(
        self,
        token: str,
        order_id: str,
        item_ids: frozenset[str],
        *,
        need_write: bool,
    ) -> AuthGrant:
        """Open a token and enforce order, mode and line scope."""
        grant = self.verify(token)
        if grant.order_id != order_id:
            raise AuthorizationError(f"grant {grant.grant_id} targets another order")
        if need_write and grant.mode != WRITE:
            raise AuthorizationError(
                f"grant {grant.grant_id} is read-only and cannot change the order"
            )
        if grant.allowed_item_ids is not None:
            outside = item_ids - grant.allowed_item_ids
            if outside:
                raise AuthorizationError(
                    f"grant {grant.grant_id} does not cover items {sorted(outside)}"
                )
        return grant

    def _seal(self, grant: AuthGrant) -> str:
        return f"{grant.grant_id}.{self._signature(grant)}"

    def _signature(self, grant: AuthGrant) -> str:
        payload = self._payload(grant)
        return hmac.new(self._secret, payload, hashlib.sha256).hexdigest()

    @staticmethod
    def _payload(grant: AuthGrant) -> bytes:
        scope = (
            "*"
            if grant.allowed_item_ids is None
            else ",".join(sorted(grant.allowed_item_ids))
        )
        raw = "|".join(
            [
                grant.grant_id,
                grant.order_id,
                grant.mode,
                repr(grant.issued_at),
                repr(grant.expires_at),
                scope,
            ]
        )
        return raw.encode()
