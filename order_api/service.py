"""Order update service: request-scoped approvals, real Marshmallow loading,
idempotent retry handling and transactional persistence.

Concurrency model
-----------------
* All per-request state (approval scope, load result, merge candidate) is
  local to :meth:`OrderUpdateService.submit_patch`; the service and its
  schemas are shared across threads but never mutated per request.
* The store takes a per-order lock for the read-merge-commit critical
  section, so concurrent updates to different orders never block or touch
  each other and retries of one order serialize correctly.
* The idempotency table deduplicates retries of the same key and lets a
  concurrent retry join an in-flight attempt and replay its receipt.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any

from marshmallow import Schema, ValidationError

from .keypaths import (
    ApprovalError,
    Disposition,
    KeyTree,
    OrderError,
    PatchLoad,
    PathTuple,
    is_empty_value,
    load_patch,
    resolve_approval_paths,
    slot_of,
    wire_key,
)
from .schemas import LegacyOrderPatchSchema, OrderSchema
from .store import IdempotencyTable, OrderStore


class ScenarioFault(RuntimeError):
    """Injected late failure used by the reproduction harness."""


@dataclass(frozen=True)
class Grant:
    token: str
    order_key: str
    convention: str
    slots: frozenset[PathTuple]
    raw_slots: tuple[str, ...]
    issued_at: float


class GrantAuthority:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._grants: dict[str, Grant] = {}

    def issue(
        self,
        order_key: str,
        slot_keys: Any,
        tree: KeyTree,
        *,
        convention: str,
    ) -> Grant:
        paths = resolve_approval_paths(tree, slot_keys)
        grant = Grant(
            token="gr_" + uuid.uuid4().hex,
            order_key=order_key,
            convention=convention,
            slots=frozenset(paths),
            raw_slots=tuple(str(key) for key in slot_keys),
            issued_at=time.time(),
        )
        with self._lock:
            self._grants[grant.token] = grant
        return grant

    def get(self, token: str) -> Grant | None:
        with self._lock:
            return self._grants.get(token)


def payload_hash(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def parse_wire_path(key: str) -> PathTuple:
    """Parse the dotted wire grammar; numeric segments become array slots."""
    return tuple(int(part) if part.isdigit() else part for part in key.split("."))


def rebase_legacy_load(load: PatchLoad) -> PatchLoad:
    """Map legacy literal dotted field paths onto canonical nested paths.

    A legacy external key such as ``"items.0.qty"`` is one declared field
    name, but its spelling follows the same dotted grammar as the new path
    protocol, so it rebases to ``("items", 0, "qty")`` for merging into the
    canonical nested order document while keeping the original wire key in
    receipts.
    """
    rebased = PatchLoad()
    for path, value in load.updates:
        raw_key = wire_key(path)
        rebased.updates.append((parse_wire_path(raw_key), value))
    for disposition in load.dispositions:
        rebased.dispositions.append(
            type(disposition)(
                path=parse_wire_path(disposition.key),
                key=disposition.key,
                state=disposition.state,
                value=disposition.value,
            )
        )
    for error in load.errors:
        canonical = parse_wire_path(error.key)
        rebased.errors.append(
            OrderError(
                code=error.code,
                key=error.key,
                path=list(canonical),
                messages=error.messages,
                slot=slot_of(canonical),
                field=canonical[-1]
                if canonical and isinstance(canonical[-1], str)
                else None,
            )
        )
    return rebased


def apply_updates(
    document: dict[str, Any], updates: list[tuple[PathTuple, Any]]
) -> list[OrderError]:
    """Apply canonical path updates onto a stored external order document.

    The document is expected to be a deep copy owned by the caller.  Returns
    structural errors (e.g. array slot out of range) without raising.
    """
    errors: list[OrderError] = []
    for path, value in updates:
        if not path:
            continue
        target: Any = document
        valid = True
        for segment in path[:-1]:
            if isinstance(segment, int):
                if not isinstance(target, list) or segment >= len(target):
                    errors.append(
                        OrderError(
                            code="slot_out_of_range",
                            key=wire_key(path),
                            path=list(path),
                            slot=segment,
                            messages=[
                                f"Array slot {segment} does not exist in the stored order."
                            ],
                        )
                    )
                    valid = False
                    break
                target = target[segment]
            else:
                if not isinstance(target, dict) or segment not in target:
                    errors.append(
                        OrderError(
                            code="path_not_found",
                            key=wire_key(path),
                            path=list(path),
                            slot=slot_of(path),
                            messages=[
                                f"Cannot locate external path {wire_key(path)} in stored order."
                            ],
                        )
                    )
                    valid = False
                    break
                target = target[segment]
        if not valid:
            continue
        last = path[-1]
        if isinstance(last, int):
            if not isinstance(target, list) or last >= len(target):
                errors.append(
                    OrderError(
                        code="slot_out_of_range",
                        key=wire_key(path),
                        path=list(path),
                        slot=last,
                        messages=[
                            f"Array slot {last} does not exist in the stored order."
                        ],
                    )
                )
                continue
            target[last] = value
        else:
            if not isinstance(target, dict):
                errors.append(
                    OrderError(
                        code="path_not_found",
                        key=wire_key(path),
                        path=list(path),
                        slot=slot_of(path),
                        messages=[f"Cannot set {wire_key(path)} on a non-object node."],
                    )
                )
                continue
            target[last] = value
    return errors


class OrderUpdateService:
    def __init__(
        self,
        store: OrderStore,
        *,
        order_schema: Schema | None = None,
        legacy_schema: Schema | None = None,
        grants: GrantAuthority | None = None,
        idempotency: IdempotencyTable | None = None,
    ) -> None:
        self.store = store
        self.order_schema = order_schema or OrderSchema()
        self.legacy_schema = legacy_schema or LegacyOrderPatchSchema()
        self.tree = KeyTree(self.order_schema)
        self.legacy_tree = KeyTree(self.legacy_schema)
        self.grants = grants or GrantAuthority()
        self.idempotency = idempotency or IdempotencyTable()

    # -- order lifecycle -------------------------------------------------

    def create_order(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            return self._receipt(
                400,
                False,
                None,
                errors=[
                    self._type_error("body", "Request body must be a JSON object.")
                ],
            )
        try:
            loaded = self.order_schema.load(payload)
        except ValidationError as error:
            return self._receipt(
                422,
                False,
                payload.get("order_id"),
                errors=self._native_errors(error, ()),
            )
        order = json.loads(json.dumps(loaded, default=str))
        order_key = str(loaded["order_id"])
        record = self.store.seed(order_key, order)
        return self._receipt(
            201, True, order_key, order=record["order"], revision=record["revision"]
        )

    def get_order(self, order_key: str) -> dict[str, Any]:
        record = self.store.get_record(order_key)
        if record is None:
            return self._receipt(
                404,
                False,
                order_key,
                errors=[
                    OrderError(
                        "not_found", order_key, [order_key], ["Order not found."]
                    ).to_dict()
                ],
            )
        return self._receipt(
            200,
            True,
            order_key,
            order=record["order"],
            revision=record["revision"],
            status_field=record["status"],
        )

    def reopen(self, order_key: str) -> dict[str, Any]:
        if not self.store.has(order_key):
            return self._receipt(
                404,
                False,
                order_key,
                errors=[
                    OrderError(
                        "not_found", order_key, [order_key], ["Order not found."]
                    ).to_dict()
                ],
            )
        record = self.store.update_status(order_key, "open")
        return self._receipt(
            200,
            True,
            order_key,
            order=record["order"],
            revision=record["revision"],
            status_field="open",
            note="order reopened for editing",
        )

    def close(self, order_key: str) -> dict[str, Any]:
        if not self.store.has(order_key):
            return self._receipt(
                404,
                False,
                order_key,
                errors=[
                    OrderError(
                        "not_found", order_key, [order_key], ["Order not found."]
                    ).to_dict()
                ],
            )
        record = self.store.update_status(order_key, "closed")
        return self._receipt(
            200,
            True,
            order_key,
            order=record["order"],
            revision=record["revision"],
            status_field="closed",
        )

    def list_orders(self) -> dict[str, Any]:
        records = self.store.snapshot()
        return {"status": 200, "ok": True, "orders": records}

    # -- grants ----------------------------------------------------------

    def issue_grant(
        self, order_key: str, payload: Any, *, convention: str
    ) -> dict[str, Any]:
        if not self.store.has(order_key):
            return self._receipt(
                404,
                False,
                order_key,
                errors=[
                    OrderError(
                        "not_found", order_key, [order_key], ["Order not found."]
                    ).to_dict()
                ],
            )
        if not isinstance(payload, dict) or not isinstance(payload.get("slots"), list):
            return self._receipt(
                400,
                False,
                order_key,
                errors=[
                    OrderError(
                        "invalid_approval",
                        "slots",
                        ["slots"],
                        ['Request body must contain a "slots" list.'],
                    ).to_dict()
                ],
            )
        tree = self.legacy_tree if convention == "v1" else self.tree
        try:
            grant = self.grants.issue(
                order_key, payload["slots"], tree, convention=convention
            )
        except ApprovalError as error:
            return self._receipt(
                422, False, order_key, errors=[e.to_dict() for e in error.errors]
            )
        return self._receipt(
            201,
            True,
            order_key,
            grant={
                "token": grant.token,
                "convention": convention,
                "slots": [wire_key(path) for path in sorted(grant.slots)],
            },
        )

    # -- patch entries ---------------------------------------------------

    def submit_v2(
        self,
        order_key: str,
        payload: Any,
        *,
        grant_token: str | None = None,
        idempotency_key: str | None = None,
        delay: float = 0.0,
        fault: str | None = None,
    ) -> dict[str, Any]:
        return self._submit(
            order_key,
            payload,
            convention="v2",
            schema=self.order_schema,
            tree=self.tree,
            grant_token=grant_token,
            idempotency_key=idempotency_key,
            delay=delay,
            fault=fault,
            rebase=False,
        )

    def submit_v1(
        self,
        order_key: str,
        payload: Any,
        *,
        grant_token: str | None = None,
        idempotency_key: str | None = None,
        delay: float = 0.0,
        fault: str | None = None,
    ) -> dict[str, Any]:
        return self._submit(
            order_key,
            payload,
            convention="v1",
            schema=self.legacy_schema,
            tree=self.legacy_tree,
            grant_token=grant_token,
            idempotency_key=idempotency_key,
            delay=delay,
            fault=fault,
            rebase=True,
        )

    def submit_internal(
        self,
        order_key: str,
        payload: Any,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Old internal-name entry: plain Marshmallow partial load.

        This path deliberately uses the schema's canonical field names with
        no dotted-path rewriting and no grant scope; it keeps working exactly
        as the pre-existing internal endpoint did.
        """
        if not self.store.has(order_key):
            return self._receipt(
                404,
                False,
                order_key,
                errors=[
                    OrderError(
                        "not_found", order_key, [order_key], ["Order not found."]
                    ).to_dict()
                ],
            )
        if not isinstance(payload, dict):
            return self._receipt(
                400,
                False,
                order_key,
                errors=[
                    self._type_error("body", "Request body must be a JSON object.")
                ],
            )
        try:
            loaded = self.order_schema.load(payload, partial=True)
        except ValidationError as error:
            return self._receipt(
                422, False, order_key, errors=self._native_errors(error, ())
            )
        updates: list[tuple[PathTuple, Any]] = []
        for key, value in loaded.items():
            updates.append(((key,), json_safe(value)))
        record = self.store.get_record(order_key)
        assert record is not None
        lock = self.store.order_lock(order_key)
        with lock:
            record = self.store.get_record(order_key)
            assert record is not None
            candidate = json.loads(json.dumps(record["order"]))
            merge_errors = apply_updates(candidate, updates)
            if merge_errors:
                return self._receipt(
                    422, False, order_key, errors=[e.to_dict() for e in merge_errors]
                )
            new_record = {
                "revision": record["revision"] + 1,
                "status": record.get("status", "open"),
                "order": candidate,
            }
            self.store.commit(order_key, new_record)
        return self._receipt(
            200,
            True,
            order_key,
            order=candidate,
            revision=new_record["revision"],
            via="internal",
        )

    # -- core ------------------------------------------------------------

    def _submit(
        self,
        order_key: str,
        payload: Any,
        *,
        convention: str,
        schema: Schema,
        tree: KeyTree,
        grant_token: str | None,
        idempotency_key: str | None,
        delay: float,
        fault: str | None,
        rebase: bool,
    ) -> dict[str, Any]:
        request_id = "req_" + uuid.uuid4().hex[:12]
        idem_key = idempotency_key or f"auto-{request_id}"
        body_hash = (
            payload_hash(payload)
            if isinstance(payload, (dict, list))
            else str(hash(payload))
        )

        decision, holder = self.idempotency.begin(order_key, idem_key, body_hash)
        if decision == "replay":
            receipt = dict(holder)  # type: ignore[arg-type]
            receipt["idempotent_replay"] = True
            return receipt
        if decision == "conflict":
            return self._receipt(
                409,
                False,
                order_key,
                request_id=request_id,
                errors=[
                    OrderError(
                        "idempotency_conflict",
                        "Idempotency-Key",
                        ["Idempotency-Key"],
                        ["Same idempotency key reused with a different request body."],
                    ).to_dict()
                ],
            )
        if decision == "wait":
            receipt = self.idempotency.wait_for(holder)  # type: ignore[arg-type]
            if receipt is None:
                return self._receipt(
                    503,
                    False,
                    order_key,
                    request_id=request_id,
                    errors=[
                        OrderError(
                            "retry_timeout",
                            "Idempotency-Key",
                            ["Idempotency-Key"],
                            ["In-flight retry did not finish in time."],
                        ).to_dict()
                    ],
                )
            receipt = dict(receipt)
            receipt["idempotent_replay"] = True
            return receipt

        # This thread owns the attempt.  Slow-response simulation happens
        # after registration so concurrent retries join this attempt.
        try:
            if delay:
                time.sleep(max(0.0, float(delay)))

            receipt = self._process_owner(
                order_key,
                payload,
                convention=convention,
                schema=schema,
                tree=tree,
                grant_token=grant_token,
                fault=fault,
                rebase=rebase,
                request_id=request_id,
            )
        except ScenarioFault as exc:
            receipt = self._receipt(
                500,
                False,
                order_key,
                request_id=request_id,
                errors=[
                    OrderError(
                        "late_failure",
                        "_server",
                        ["_server"],
                        [f"Injected late failure: {exc}"],
                    ).to_dict()
                ],
            )
        self.idempotency.complete(order_key, idem_key, receipt)
        return receipt

    def _process_owner(
        self,
        order_key: str,
        payload: Any,
        *,
        convention: str,
        schema: Schema,
        tree: KeyTree,
        grant_token: str | None,
        fault: str | None,
        rebase: bool,
        request_id: str,
    ) -> dict[str, Any]:
        if not self.store.has(order_key):
            return self._receipt(
                404,
                False,
                order_key,
                request_id=request_id,
                errors=[
                    OrderError(
                        "not_found", order_key, [order_key], ["Order not found."]
                    ).to_dict()
                ],
            )
        if not isinstance(payload, dict):
            return self._receipt(
                400,
                False,
                order_key,
                request_id=request_id,
                errors=[
                    self._type_error("body", "Request body must be a JSON object.")
                ],
            )

        approved: set[PathTuple] = set()
        grant_info: dict[str, Any] | None = None
        if grant_token:
            grant = self.grants.get(grant_token)
            if grant is None:
                return self._receipt(
                    400,
                    False,
                    order_key,
                    request_id=request_id,
                    errors=[
                        OrderError(
                            "invalid_grant",
                            "grant",
                            ["grant"],
                            ["Unknown or expired approval grant token."],
                        ).to_dict()
                    ],
                )
            if grant.order_key != order_key or grant.convention != convention:
                return self._receipt(
                    403,
                    False,
                    order_key,
                    request_id=request_id,
                    errors=[
                        OrderError(
                            "grant_scope_mismatch",
                            "grant",
                            ["grant"],
                            ["Approval grant is bound to another order or protocol."],
                        ).to_dict()
                    ],
                )
            approved = set(grant.slots)
            grant_info = {
                "token": grant.token,
                "slots": [wire_key(path) for path in sorted(grant.slots)],
            }

        load = load_patch(schema, payload, approved, tree=tree)
        if rebase:
            load = rebase_legacy_load(load)

        if load.native:
            disposition_dicts = [
                Disposition(
                    path=path,
                    key=wire_key(path),
                    state="explicit_empty" if is_empty_value(value) else "applied",
                    value=value,
                ).to_dict()
                for path, value in load.updates
            ]
            applied_dicts = list(disposition_dicts)
        else:
            disposition_dicts = [
                disposition.to_dict() for disposition in load.dispositions
            ]
            applied_dicts = [
                disposition.to_dict()
                for disposition in load.dispositions
                if disposition.state in ("applied", "explicit_empty")
            ]

        if load.errors:
            return self._receipt(
                422,
                False,
                order_key,
                request_id=request_id,
                errors=[error.to_dict() for error in load.errors],
                dispositions=disposition_dicts,
                grant=grant_info,
            )

        lock = self.store.order_lock(order_key)
        with lock:
            record = self.store.get_record(order_key)
            assert record is not None
            candidate = json.loads(json.dumps(record["order"]))
            merge_errors = apply_updates(candidate, load.updates)
            if merge_errors:
                return self._receipt(
                    422,
                    False,
                    order_key,
                    request_id=request_id,
                    errors=[error.to_dict() for error in merge_errors],
                    dispositions=disposition_dicts,
                    grant=grant_info,
                )
            if fault == "late_commit":
                # The candidate is a private deep copy and nothing has been
                # written yet; raising here leaves the stored order intact.
                raise ScenarioFault("simulated failure immediately before commit")
            new_record = {
                "revision": record["revision"] + 1,
                "status": record.get("status", "open"),
                "order": candidate,
            }
            self.store.commit(order_key, new_record)

        return self._receipt(
            200,
            True,
            order_key,
            request_id=request_id,
            order=candidate,
            revision=new_record["revision"],
            dispositions=disposition_dicts,
            applied=applied_dicts,
            grant=grant_info,
            via=convention,
        )

    # -- helpers ---------------------------------------------------------

    @staticmethod
    def _type_error(key: str, message: str) -> dict[str, Any]:
        return OrderError("type", key, key.split("."), [message]).to_dict()

    @staticmethod
    def _native_errors(
        error: ValidationError, prefix: PathTuple
    ) -> list[dict[str, Any]]:
        from .keypaths import (
            _error_from_validation,  # local import keeps module surface small
        )

        return [
            e.to_dict()
            for e in _error_from_validation(error, prefix, code="validation_failed")
        ]

    @staticmethod
    def _receipt(
        status: int,
        ok: bool,
        order_key: str | None,
        *,
        request_id: str | None = None,
        errors: list[dict[str, Any]] | None = None,
        order: dict[str, Any] | None = None,
        revision: int | None = None,
        status_field: str | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        receipt: dict[str, Any] = {
            "status": status,
            "ok": ok,
            "request_id": request_id or ("req_" + uuid.uuid4().hex[:12]),
            "order_id": order_key,
            "errors": errors or [],
        }
        if order is not None:
            receipt["order"] = order
        if revision is not None:
            receipt["revision"] = revision
        if status_field is not None:
            receipt["order_status"] = status_field
        receipt.update(extra)
        return receipt


def json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))
