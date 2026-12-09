"""Minimal deterministic JSON Schema validator for the acceptance definitions.

Only the keywords used by the revision forests are implemented.  `$ref` is
resolved by node identity inside a single revision, never by shared `$id`, so
two revisions that publish the same address remain independent.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class SchemaError(ValueError):
    pass


def _json_type_matches(instance: Any, type_name: str) -> bool:
    if type_name == "null":
        return instance is None
    if type_name == "boolean":
        return isinstance(instance, bool)
    if type_name == "integer":
        return isinstance(instance, int) and not isinstance(instance, bool)
    if type_name == "number":
        return isinstance(instance, (int, float)) and not isinstance(instance, bool)
    if type_name == "string":
        return isinstance(instance, str)
    if type_name == "array":
        return isinstance(instance, list)
    if type_name == "object":
        return isinstance(instance, dict)
    raise SchemaError(f"unsupported JSON Schema type: {type_name}")


@dataclass
class Node:
    schema: dict[str, Any]
    root: dict[str, Any]
    path: str


class Validator:
    """Validate one JSON instance against one revision root."""

    def __init__(self, root: dict[str, Any], revision_key: str) -> None:
        self.root = root
        self.revision_key = revision_key

    def validate(self, instance: Any) -> tuple[bool, str]:
        return self._check(Node(self.root, self.root, "#"), instance)

    def validate_property(self, pointer: str, instance: Any) -> tuple[bool, str]:
        """Validate a property subschema addressed by a JSON pointer."""
        if not pointer.startswith("/"):
            raise SchemaError(f"invalid JSON pointer {pointer!r}")
        current: Any = self.root
        for token in pointer[1:].split("/"):
            token = token.replace("~1", "/").replace("~0", "~")
            if not isinstance(current, dict) or token not in current:
                raise SchemaError(
                    f"{self.revision_key} property pointer {pointer!r} does not resolve"
                )
            current = current[token]
        if not isinstance(current, dict):
            raise SchemaError(
                f"{self.revision_key} property pointer {pointer!r} is not a schema"
            )
        return self._check(Node(current, self.root, pointer), instance)

    def _resolve_ref(self, ref: str, current: Node) -> Node:
        if not ref.startswith("#/"):
            raise SchemaError(
                f"{self.revision_key} cannot resolve non-local $ref {ref!r}"
            )
        target: Any = self.root
        for token in ref[2:].split("/"):
            token = token.replace("~1", "/").replace("~0", "~")
            if not isinstance(target, dict) or token not in target:
                raise SchemaError(
                    f"{self.revision_key} has a dangling $ref {ref!r}"
                )
            target = target[token]
        if not isinstance(target, dict):
            raise SchemaError(f"{self.revision_key} $ref {ref!r} is not a schema")
        return Node(target, self.root, "#/" + ref[2:])

    def _check(self, node: Node, instance: Any) -> tuple[bool, str]:
        schema = node.schema

        ref = schema.get("$ref")
        if ref is not None:
            return self._check(self._resolve_ref(str(ref), node), instance)

        type_spec = schema.get("type")
        if type_spec is not None:
            accepted = type_spec if isinstance(type_spec, list) else [type_spec]
            if not any(_json_type_matches(instance, str(name)) for name in accepted):
                return False, f"{node.path}: expected type {accepted}"

        if "const" in schema and instance != schema["const"]:
            return False, f"{node.path}: expected const {schema['const']!r}"

        if "enum" in schema and instance not in schema["enum"]:
            return False, f"{node.path}: value is outside enum"

        if "oneOf" in schema:
            branches = schema["oneOf"]
            matches = 0
            for index, branch in enumerate(branches):
                ok, _ = self._check(Node(branch, node.root, f"{node.path}/oneOf/{index}"), instance)
                if ok:
                    matches += 1
            if matches != 1:
                return False, f"{node.path}: oneOf matched {matches} branches"

        if "anyOf" in schema:
            for index, branch in enumerate(schema["anyOf"]):
                ok, _ = self._check(Node(branch, node.root, f"{node.path}/anyOf/{index}"), instance)
                if ok:
                    break
            else:
                return False, f"{node.path}: no anyOf branch matched"

        if "allOf" in schema:
            for index, branch in enumerate(schema["allOf"]):
                ok, detail = self._check(Node(branch, node.root, f"{node.path}/allOf/{index}"), instance)
                if not ok:
                    return False, detail

        if isinstance(instance, str):
            if "minLength" in schema and len(instance) < int(schema["minLength"]):
                return False, f"{node.path}: shorter than minLength"
            if "maxLength" in schema and len(instance) > int(schema["maxLength"]):
                return False, f"{node.path}: longer than maxLength"
            if "pattern" in schema:
                import re

                if re.search(str(schema["pattern"]), instance) is None:
                    return False, f"{node.path}: pattern mismatch"
            if schema.get("format") == "date-time":
                from dateutil.parser import isoparse

                try:
                    isoparse(instance)
                except (TypeError, ValueError):
                    return False, f"{node.path}: invalid RFC 3339 date-time"

        if isinstance(instance, (int, float)) and not isinstance(instance, bool):
            if "minimum" in schema and instance < schema["minimum"]:
                return False, f"{node.path}: below minimum"
            if "maximum" in schema and instance > schema["maximum"]:
                return False, f"{node.path}: above maximum"

        if isinstance(instance, dict):
            required = schema.get("required", [])
            for name in required:
                if name not in instance:
                    return False, f"{node.path}: missing required property {name!r}"
            properties = schema.get("properties", {})
            additional = schema.get("additionalProperties", True)
            for name, value in instance.items():
                if name in properties:
                    ok, detail = self._check(
                        Node(properties[name], node.root, f"{node.path}/properties/{name}"),
                        value,
                    )
                    if not ok:
                        return False, detail
                elif additional is False:
                    return False, f"{node.path}: unexpected property {name!r}"
                elif isinstance(additional, dict):
                    ok, detail = self._check(
                        Node(additional, node.root, f"{node.path}/additionalProperties"),
                        value,
                    )
                    if not ok:
                        return False, detail

        if isinstance(instance, list):
            items = schema.get("items")
            if isinstance(items, dict):
                for index, value in enumerate(instance):
                    ok, detail = self._check(
                        Node(items, node.root, f"{node.path}/items"), value
                    )
                    if not ok:
                        return False, detail

        return True, ""
