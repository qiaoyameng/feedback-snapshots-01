"""Path-aware loading for the external order partial-update protocol.

Two wire dialects share one update entry point:

* Legacy clients send flat keys in which dots are ordinary characters of the
  declared external field name.  For such a client ``"items.0.sku"`` is one
  literal field (declared with ``data_key="items.0.sku"``).
* New clients send the same-looking string as a path through nested schemas
  and list slots: ``items`` -> slot ``0`` -> cell ``sku``.

Exact declared external keys always win over dotted-path parsing, so a legacy
literal entry keeps working even when a nested field shares its first segment.

The engine never re-implements type conversion or validation: every cell is
deserialized through the real :class:`marshmallow.fields.Field` /
:class:`marshmallow.Schema` machinery.  This module only owns key
classification, the exact per-request approval scope and error provenance.
All per-request state is local to a call; schema and field objects are never
mutated, which keeps shared schema declarations safe across concurrent
requests.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from weakref import WeakKeyDictionary

from marshmallow import Schema, ValidationError
from marshmallow.constants import missing as ma_missing
from marshmallow.fields import Field
from marshmallow.fields import List as ListField
from marshmallow.fields import Nested as NestedField
from marshmallow.utils import is_sequence_but_not_string

PathTuple = tuple[str | int, ...]

#: Sentinel for list slots that no incoming key addressed.  The expander fills
#: sparse index holes with this so the driver never validates untouched slots.
UNTOUCHED = object()

SCHEMA_ERROR_KEY = "_schema"


@dataclass(frozen=True)
class ResolvedKey:
    """Result of resolving one external wire key against a schema tree."""

    wire: str
    path: PathTuple
    kind: str
    attr: str | None = None
    field: Field | None = None
    schema: Schema | None = None
    slot: int | None = None


@dataclass
class OrderError:
    """A validation problem mapped back to the original external key/slot."""

    code: str
    key: str
    path: list[str | int]
    messages: list[str]
    slot: int | None = None
    field: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "key": self.key,
            "path": list(self.path),
            "slot": self.slot,
            "field": self.field,
            "messages": list(self.messages),
        }


@dataclass
class Disposition:
    """How one addressed/approved cell was treated by this request."""

    path: PathTuple
    key: str
    state: str  # "applied" | "explicit_empty" | "absent_approved"
    value: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": list(self.path),
            "key": self.key,
            "state": self.state,
            "value": self.value,
        }


@dataclass
class PatchLoad:
    """Outcome of loading one sparse order patch."""

    updates: list[tuple[PathTuple, Any]] = field(default_factory=list)
    dispositions: list[Disposition] = field(default_factory=list)
    errors: list[OrderError] = field(default_factory=list)
    #: True when the lean native fast path was used (canonical payload, no
    #: grants).  In that case ``dispositions`` is intentionally empty; the
    #: service assembles receipt audit data from ``updates``.
    native: bool = False

    @property
    def ok(self) -> bool:
        return not self.errors


def wire_key(path: PathTuple) -> str:
    """Render a canonical path back to the external dotted wire spelling."""
    return ".".join(str(segment) for segment in path)


def parse_dotted_key(key: str) -> PathTuple:
    """Parse the dotted wire grammar; numeric segments become array slots."""
    return tuple(int(part) if part.isdigit() else part for part in key.split("."))


def slot_of(path: PathTuple) -> int | None:
    """Return the first array slot index in a path, if any."""
    for segment in path:
        if isinstance(segment, int):
            return segment
    return None


def is_empty_value(value: Any) -> bool:
    """True for values that count as an explicit empty (vs. absent)."""
    return value is None or value == "" or value == [] or value == {}


def jsonable(value: Any) -> Any:
    """Convert marshmallow-loaded Python values into JSON-persistable values."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    if isinstance(value, Mapping):
        return {key: jsonable(item) for key, item in value.items()}
    return value


def _external_map(schema: Schema) -> dict[str, tuple[str, Field]]:
    return {
        (field_obj.data_key if field_obj.data_key is not None else attr_name): (
            attr_name,
            field_obj,
        )
        for attr_name, field_obj in schema.load_fields.items()
    }


class KeyTree:
    """Immutable view over a schema's external-key / nested-list tree."""

    def __init__(self, schema: Schema):
        self.root = schema
        self.root_external = _external_map(schema)

    def resolve(self, wire: str) -> ResolvedKey | None:
        """Resolve a raw wire key to a canonical path.

        Exact declared external keys (including dotted legacy ``data_key``
        literals) match first.  Otherwise the key is parsed as a dotted path
        through nested schemas and numeric list slots.
        """
        exact = self.root_external.get(wire)
        if exact is not None:
            attr_name, field_obj = exact
            return ResolvedKey(
                wire=wire,
                path=(wire,),
                kind="literal",
                attr=attr_name,
                field=field_obj,
                schema=self.root,
            )

        parts = wire.split(".")
        schema: Schema = self.root
        prefix: list[str | int] = []
        index = 0
        while index < len(parts):
            segment = parts[index]
            hit = _external_map(schema).get(segment)
            if hit is None:
                return None
            attr_name, field_obj = hit
            prefix.append(segment)
            index += 1

            if isinstance(field_obj, ListField):
                inner = field_obj.inner
                if index >= len(parts):
                    return ResolvedKey(
                        wire, tuple(prefix), "list", attr_name, field_obj, schema
                    )
                slot_part = parts[index]
                if not slot_part.isdigit():
                    return None
                slot = int(slot_part)
                prefix.append(slot)
                index += 1
                if isinstance(inner, NestedField):
                    child_schema = inner.schema
                    if index >= len(parts):
                        return ResolvedKey(
                            wire,
                            tuple(prefix),
                            "list_slot",
                            attr_name,
                            field_obj,
                            child_schema,
                            slot,
                        )
                    schema = child_schema
                    continue
                if index != len(parts):
                    return None
                return ResolvedKey(
                    wire,
                    tuple(prefix),
                    "list_cell",
                    attr_name,
                    inner,
                    schema,
                    slot,
                )

            if isinstance(field_obj, NestedField):
                schema = field_obj.schema
                if index >= len(parts):
                    return ResolvedKey(
                        wire, tuple(prefix), "nested", attr_name, field_obj, schema
                    )
                continue

            if index != len(parts):
                return None
            return ResolvedKey(
                wire,
                tuple(prefix),
                "scalar",
                attr_name,
                field_obj,
                schema,
                slot=slot_of(tuple(prefix)),
            )

        return None


_TREE_CACHE: WeakKeyDictionary[Schema, KeyTree] = WeakKeyDictionary()


def get_tree(schema: Schema) -> KeyTree:
    """Return a cached immutable :class:`KeyTree` for a schema instance."""
    tree = _TREE_CACHE.get(schema)
    if tree is None:
        tree = KeyTree(schema)
        _TREE_CACHE[schema] = tree
    return tree


def resolve_approval_paths(tree: KeyTree, slot_keys: Any) -> set[PathTuple]:
    """Validate grant slot strings and return canonical approved cell paths.

    Raises :class:`ApprovalError` (with structured bad keys) when a slot does
    not resolve to an exact schema cell.  The returned set is the *entire*
    approval scope: nothing outside it may be excused.
    """
    if not isinstance(slot_keys, (list, tuple, set, frozenset)):
        raise ApprovalError(
            [
                OrderError(
                    "invalid_approval",
                    "slots",
                    ["slots"],
                    ["approval slots must be a list of dotted keys."],
                )
            ]
        )
    approved: set[PathTuple] = set()
    bad: list[OrderError] = []
    for raw_key in slot_keys:
        if not isinstance(raw_key, str) or not raw_key:
            bad.append(
                OrderError(
                    code="invalid_approval",
                    key=str(raw_key),
                    path=[str(raw_key)],
                    messages=["Approval slot must be a non-empty string."],
                )
            )
            continue
        resolved = tree.resolve(raw_key)
        if resolved is None or resolved.kind not in {
            "scalar",
            "literal",
            "list_cell",
            "list_slot",
        }:
            canonical = parse_dotted_key(raw_key)
            bad.append(
                OrderError(
                    code="invalid_approval",
                    key=raw_key,
                    path=list(canonical),
                    slot=slot_of(canonical),
                    messages=[
                        "Approved slot does not match an exact declared order cell."
                    ],
                )
            )
            continue
        # A "list_slot" approval (e.g. "items.0") approves the whole slot
        # object's missing cells?  The protocol only grants exact cells; reject
        # bare slot grants to keep scope exact.
        if resolved.kind == "list_slot":
            bad.append(
                OrderError(
                    code="invalid_approval",
                    key=raw_key,
                    path=list(resolved.path),
                    slot=resolved.slot,
                    messages=[
                        "Approval must name an exact cell (e.g. items.0.sku), "
                        "not a whole list slot."
                    ],
                )
            )
            continue
        approved.add(resolved.path)
    if bad:
        raise ApprovalError(bad)
    return approved


class ApprovalError(Exception):
    """Raised when an approval grant cannot be resolved to exact cells."""

    def __init__(self, errors: list[OrderError]):
        self.errors = errors
        super().__init__("invalid approval scope")


def flatten_native_errors(
    messages: Any, prefix: PathTuple = ()
) -> list[tuple[PathTuple, list[str]]]:
    """Flatten marshmallow's nested error tree into external-path error lists.

    Dict string keys are external field segments; integer keys are array slots;
    ``_schema`` errors belong to the node at ``prefix``.
    """
    flattened: list[tuple[PathTuple, list[str]]] = []
    if isinstance(messages, dict):
        for key, value in messages.items():
            if key == SCHEMA_ERROR_KEY:
                flattened.extend(flatten_native_errors(value, prefix))
            elif isinstance(key, int):
                flattened.extend(flatten_native_errors(value, prefix + (key,)))
            else:
                flattened.extend(flatten_native_errors(value, prefix + (str(key),)))
    elif isinstance(messages, list):
        strings = [str(item) for item in messages if not isinstance(item, (dict, list))]
        if strings:
            flattened.append((prefix, strings))
        for item in messages:
            if isinstance(item, (dict, list)):
                flattened.extend(flatten_native_errors(item, prefix))
    elif messages is not None:
        flattened.append((prefix, [str(messages)]))
    return flattened


def _error_from_validation(
    error: ValidationError, path: PathTuple, *, code: str = "invalid"
) -> list[OrderError]:
    errors: list[OrderError] = []
    for sub_path, messages in flatten_native_errors(error.messages, path):
        leaf_field = next(
            (segment for segment in reversed(sub_path) if isinstance(segment, str)),
            None,
        )
        errors.append(
            OrderError(
                code=code,
                key=wire_key(sub_path),
                path=list(sub_path),
                slot=slot_of(sub_path),
                field=leaf_field,
                messages=messages,
            )
        )
    if not errors:
        errors.append(
            OrderError(
                code=code,
                key=wire_key(path),
                path=list(path),
                slot=slot_of(path),
                field=path[-1] if path and isinstance(path[-1], str) else None,
                messages=[str(error)],
            )
        )
    return errors


def _expand_dotted(
    payload: Mapping[str, Any], tree: KeyTree
) -> tuple[dict, set[PathTuple]]:
    """Expand dotted wire keys into a nested external-key structure.

    Returns the nested structure and the set of container paths that were
    synthetically created by expansion (as opposed to sent natively).
    """
    nested: dict[str, Any] = {}
    synthetic: set[PathTuple] = set()

    def ensure_container(parent: dict | list, segment: str | int, *, is_index: bool):
        if isinstance(parent, dict):
            return parent.setdefault(segment, None)  # type: ignore[return-value]
        raise TypeError("internal: container mismatch")

    for raw_key, value in payload.items():
        if not isinstance(raw_key, str):
            continue
        exact = tree.root_external.get(raw_key)
        if exact is not None or "." not in raw_key:
            # Native/legacy exact entry: keep the original value untouched.
            nested[raw_key] = value
            continue
        resolved = tree.resolve(raw_key)
        if resolved is None:
            # Leave it for the driver/native validation to report as unknown.
            nested[raw_key] = value
            continue
        segments = resolved.path
        _set_path(nested, segments, value, synthetic)
    return nested, synthetic


def _set_path(
    root: dict, segments: PathTuple, value: Any, synthetic: set[PathTuple]
) -> None:
    current: Any = root
    path: PathTuple = ()
    for depth, segment in enumerate(segments):
        path = path + (segment,)
        is_last = depth == len(segments) - 1
        if isinstance(segment, int):
            # ``current`` is the list that owns this array slot.
            while len(current) <= segment:
                current.append(UNTOUCHED)
            if is_last:
                current[segment] = value
                return
            next_segment = segments[depth + 1]
            if current[segment] is UNTOUCHED or not isinstance(
                current[segment], (dict, list)
            ):
                current[segment] = [] if isinstance(next_segment, int) else {}
                synthetic.add(path)
            current = current[segment]
        else:
            if is_last:
                current[segment] = value
                return
            next_segment = segments[depth + 1]
            existing = current.get(segment, UNTOUCHED)
            if existing is UNTOUCHED or not isinstance(existing, (dict, list)):
                current[segment] = [] if isinstance(next_segment, int) else {}
                synthetic.add(path)
            current = current[segment]


def load_patch(
    schema: Schema,
    payload: Mapping[str, Any],
    approved: set[PathTuple] | frozenset[PathTuple] | None = None,
    *,
    root_patch: bool = True,
    tree: KeyTree | None = None,
) -> PatchLoad:
    """Load a sparse external patch through real Marshmallow.

    :param schema: The root order schema (a shared instance is safe; this
        function only reads it).
    :param payload: Parsed JSON object with native nested keys and/or dotted
        external keys.
    :param approved: Exact canonical cell paths granted for *this* request.
        Missing cells outside this set are still required inside touched
        slots.
    :param root_patch: When True (the order PATCH entry), absent root fields
        are treated as untouched.  Inside nested slots the strict cell policy
        plus the approval set applies.
    :param tree: Optional pre-built :class:`KeyTree` (used by the service).
    """
    approved = set(approved or ())
    result = PatchLoad()
    tree = tree or get_tree(schema)
    external_map = tree.root_external

    # One classification scan over the incoming top-level keys.
    canonical = True
    dotted_present = False
    for key in payload:
        if not isinstance(key, str):
            canonical = False
            break
        if "." in key:
            dotted_present = True
        if key not in external_map:
            canonical = False

    # Fast path: a canonical native patch with no precise grants is validated
    # by one ordinary Schema.load call with the same arguments as the
    # pre-feature endpoint whenever nothing is absent.  Absent root fields are
    # excused for PATCH semantics via bare root attribute names; present
    # nested slots stay strictly validated because the partial collection
    # contains no dotted prefixes.
    if canonical and not dotted_present and not approved:
        if root_patch:
            absent_attrs = [
                attr_name
                for external_key, (attr_name, _field) in external_map.items()
                if external_key not in payload
            ]
            partial_arg: Any = absent_attrs or None
        else:
            partial_arg = None
        try:
            schema.load(payload, partial=partial_arg)
        except ValidationError as error:
            result.errors.extend(
                _error_from_validation(error, (), code="validation_failed")
            )
            return result
        # Lean hot path: only the path updates needed for the merge.  Receipt
        # dispositions are assembled by the service from these updates.
        for key, value in payload.items():
            result.updates.append(((key,), value))
        result.native = True
        return result

    nested, synthetic = _expand_dotted(payload, tree)

    # Unknown dotted keys that did not resolve are reported explicitly.
    for raw_key in payload:
        if not isinstance(raw_key, str) or "." not in raw_key:
            continue
        resolved = tree.resolve(raw_key)
        if resolved is None:
            canonical = parse_dotted_key(raw_key)
            result.errors.append(
                OrderError(
                    code="unknown_field",
                    key=raw_key,
                    path=list(canonical),
                    slot=slot_of(canonical),
                    messages=[f"Unknown external field or path: {raw_key!r}."],
                )
            )

    _drive_node(
        schema,
        nested,
        (),
        approved=approved,
        synthetic=synthetic,
        root_patch=root_patch,
        result=result,
    )

    # Approved cells that were never sent are recorded as absent-approved.
    addressed = {path for path, _value in result.updates}
    for path in sorted(approved):
        if path not in addressed and not any(
            error.path == list(path) for error in result.errors
        ):
            result.dispositions.append(
                Disposition(path=path, key=wire_key(path), state="absent_approved")
            )
    return result


def _record_field_error(
    result: PatchLoad,
    error: ValidationError,
    path: PathTuple,
    *,
    code: str,
) -> None:
    result.errors.extend(_error_from_validation(error, path, code=code))


def _deserialize_leaf(
    result: PatchLoad,
    field_obj: Field,
    raw: Any,
    external_key: str,
    node_data: Mapping[str, Any],
    path: PathTuple,
) -> None:
    try:
        loaded = field_obj.deserialize(raw, external_key, node_data)
    except ValidationError as error:
        code = "null" if _is_null_error(error) else "validation_failed"
        _record_field_error(result, error, path, code=code)
        return
    value = jsonable(loaded)
    result.updates.append((path, value))
    result.dispositions.append(
        Disposition(
            path=path,
            key=wire_key(path),
            state="explicit_empty" if is_empty_value(raw) else "applied",
            value=value,
        )
    )


def _is_null_error(error: ValidationError) -> bool:
    for _path, messages in flatten_native_errors(error.messages):
        if any("may not be null" in message for message in messages):
            return True
    return False


def _drive_node(
    schema: Schema,
    data: Mapping[str, Any],
    prefix: PathTuple,
    *,
    approved: set[PathTuple],
    synthetic: set[PathTuple],
    root_patch: bool,
    result: PatchLoad,
) -> None:
    for attr_name, field_obj in schema.load_fields.items():
        external_key = (
            field_obj.data_key if field_obj.data_key is not None else attr_name
        )
        path = prefix + (external_key,)
        present = external_key in data
        raw = data.get(external_key, None) if present else None

        if isinstance(field_obj, ListField):
            if not present:
                continue
            if path in synthetic:
                _drive_sparse_list(
                    result,
                    field_obj,
                    raw,
                    path,
                    approved=approved,
                    synthetic=synthetic,
                )
            else:
                _load_whole_field(result, field_obj, raw, external_key, data, path)
            continue

        if isinstance(field_obj, NestedField):
            if not present:
                continue
            if path in synthetic:
                # Synthetic single nested container created by expansion.
                if isinstance(raw, Mapping):
                    _drive_node(
                        field_obj.schema,
                        raw,
                        path,
                        approved=approved,
                        synthetic=synthetic,
                        root_patch=False,
                        result=result,
                    )
                else:
                    _load_whole_field(result, field_obj, raw, external_key, data, path)
            else:
                _load_whole_field(result, field_obj, raw, external_key, data, path)
            continue

        # Plain scalar leaf.
        if not present:
            if path in approved:
                # Recorded centrally after the walk as absent_approved.
                continue
            if prefix == () and root_patch:
                # Root PATCH: absent top-level fields are simply untouched.
                continue
            if field_obj.required:
                try:
                    field_obj.deserialize(ma_missing, external_key, data)
                except ValidationError as error:
                    _record_field_error(result, error, path, code="required")
            continue

        _deserialize_leaf(result, field_obj, raw, external_key, data, path)


def _drive_sparse_list(
    result: PatchLoad,
    list_field: ListField,
    raw: Any,
    path: PathTuple,
    *,
    approved: set[PathTuple],
    synthetic: set[PathTuple],
) -> None:
    if not is_sequence_but_not_string(raw):
        _record_field_error(result, list_field.make_error("invalid"), path, code="type")
        return

    inner = list_field.inner
    if isinstance(inner, NestedField):
        child_schema = inner.schema
        for index, slot_raw in enumerate(raw):
            slot_path = path + (index,)
            if slot_raw is UNTOUCHED:
                continue
            if not isinstance(slot_raw, Mapping):
                result.errors.append(
                    OrderError(
                        code="type",
                        key=wire_key(slot_path),
                        path=list(slot_path),
                        slot=index,
                        field=path[-1] if path else None,
                        messages=[child_schema.error_messages["type"]],
                    )
                )
                continue
            _drive_node(
                child_schema,
                slot_raw,
                slot_path,
                approved=approved,
                synthetic=synthetic,
                root_patch=False,
                result=result,
            )
        return

    # Scalar list addressed through dotted cell paths (e.g. tags.0).
    for index, cell_raw in enumerate(raw):
        cell_path = path + (index,)
        if cell_raw is UNTOUCHED:
            continue
        _deserialize_leaf(
            result, inner, cell_raw, str(path[-1]) if path else "item", {}, cell_path
        )


def _load_whole_field(
    result: PatchLoad,
    field_obj: Field,
    raw: Any,
    external_key: str,
    node_data: Mapping[str, Any],
    path: PathTuple,
) -> None:
    """Validate a natively-sent field value through the real field."""
    try:
        loaded = field_obj.deserialize(raw, external_key, node_data)
    except ValidationError as error:
        code = "null" if _is_null_error(error) else "validation_failed"
        _record_field_error(result, error, path, code=code)
        return
    value = jsonable(loaded)
    result.updates.append((path, value))
    result.dispositions.append(
        Disposition(
            path=path,
            key=wire_key(path),
            state="explicit_empty" if is_empty_value(raw) else "applied",
            value=value,
        )
    )
