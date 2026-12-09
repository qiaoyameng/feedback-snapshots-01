"""Turn an approved grant into the autogenerate scope gate.

The :class:`ScopeGate` is the single place that decides whether a
reflected or metadata object belongs to the team that holds a given
:class:`~.authorization.Grant`.  It also exposes ``include_name`` /
``include_object`` callables shaped exactly like the
:paramref:`.EnvironmentContext.configure.include_name` and
:paramref:`.EnvironmentContext.configure.include_object` hooks, so an
autogenerate run can be confined to one approved scope.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from typing import TYPE_CHECKING

from .authorization import AuthorizationPin

if TYPE_CHECKING:
    from sqlalchemy.sql.schema import SchemaItem

    from .authorization import Grant

#: object types whose parent table carries the scope decision
_TABLE_SCOPED_TYPES = frozenset(
    {
        "column",
        "index",
        "unique_constraint",
        "foreign_key_constraint",
        "check_constraint",
        "table_comment",
    }
)


def qualified_name(schema: str | None, name: str) -> str:
    return f"{schema}.{name}" if schema else name


@dataclass(frozen=True)
class ScopeDecision:
    """The outcome of asking the gate about one object."""

    allowed: bool
    reason: str
    schema: str | None
    owner: str


class ScopeGate:
    """Confines one autogenerate run to one approved grant version."""

    def __init__(self, grant: Grant) -> None:
        self._grant = grant
        self._pin = AuthorizationPin.for_grant(grant)

    @property
    def grant(self) -> Grant:
        return self._grant

    @property
    def pin(self) -> AuthorizationPin:
        return self._pin

    @property
    def owner(self) -> str:
        return self._grant.scope.owner

    @property
    def namespaces(self) -> frozenset[str | None]:
        return self._grant.scope.namespaces

    def covers_namespace(self, schema: str | None) -> bool:
        return self._grant.covers_namespace(schema)

    def decide(self, schema: str | None) -> ScopeDecision:
        if self.covers_namespace(schema):
            return ScopeDecision(
                True, "namespace covered by approved grant", schema, self.owner
            )
        return ScopeDecision(
            False,
            "namespace belongs to another team and is outside the approved "
            "scope; no candidate action may be emitted for it",
            schema,
            self.owner,
        )

    # -- env.py compatible hooks -----------------------------------------

    def include_name(
        self,
        name: str | None,
        type_: str,
        parent_names: dict[str, Any],
    ) -> bool:
        """``include_name`` hook: filter schema/table/column names early."""

        if type_ == "schema":
            return name is None or self.covers_namespace(name)
        if type_ == "table":
            schema = parent_names.get("schema_name")
            return self.covers_namespace(schema)
        # columns and constraints are decided through their parent table
        return True

    def include_object(
        self,
        object_: SchemaItem,
        name: str | None,
        type_: str,
        reflected: bool,
        compare_to: SchemaItem | None,
    ) -> bool:
        """``include_object`` hook: belt-and-braces object-level filter."""

        schema = self._object_schema(object_, type_)
        if schema is None and type_ in _TABLE_SCOPED_TYPES:
            table = getattr(object_, "table", None)
            if table is not None:
                schema = table.schema
        return self.covers_namespace(schema)

    @staticmethod
    def _object_schema(object_: SchemaItem, type_: str) -> str | None:
        if type_ == "table":
            return getattr(object_, "schema", None)
        table = getattr(object_, "table", None)
        if table is not None:
            return table.schema
        return None
