"""Helpers for verifying the read scale of the paginated reader."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class QueryCounter:
    """Counts read queries and rows returned by one Tortoise connection.

    The connection's read entry points are wrapped after schema creation so
    that seeding/DDL traffic is not counted. The wrapper functions are assigned
    as instance attributes; the originals are bound methods captured before
    replacement.
    """

    connection: Any
    queries: list[str] = field(default_factory=list)
    parameters: list[list[Any] | None] = field(default_factory=list)
    rows_fetched: list[int] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._orig_dict = self.connection.execute_query_dict
        self._orig_query = self.connection.execute_query
        connection = self.connection
        counter = self

        async def counted_query_dict(query: str, values: list[Any] | None = None) -> list[dict]:
            counter.queries.append(query)
            counter.parameters.append(values)
            rows = await counter._orig_dict(query, values)
            counter.rows_fetched.append(len(rows))
            return rows

        async def counted_query(
            query: str, values: list[Any] | None = None
        ) -> tuple[int, list[dict]]:
            counter.queries.append(query)
            counter.parameters.append(values)
            result = await counter._orig_query(query, values)
            if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], list):
                counter.rows_fetched.append(len(result[1]))
            return result

        connection.execute_query_dict = counted_query_dict
        connection.execute_query = counted_query

    def restore(self) -> None:
        self.connection.execute_query_dict = self._orig_dict
        self.connection.execute_query = self._orig_query

    @property
    def read_query_count(self) -> int:
        return len(self.queries)

    @property
    def total_rows_fetched(self) -> int:
        return sum(self.rows_fetched)

    def edge_queries(self) -> list[str]:
        return [query for query in self.queries if "ql_relation_edge" in query]

    def edge_id_parameters(self) -> list[Any]:
        """Return bound parameter lists that feed ``sample_id IN (...)``."""
        incoming: list[Any] = []
        for query, values in zip(self.queries, self.parameters, strict=True):
            if "ql_relation_edge" in query and values:
                incoming.extend(values)
        return incoming

    def summary(self) -> dict[str, int]:
        return {
            "read_queries": self.read_query_count,
            "rows_fetched": self.total_rows_fetched,
            "edge_queries": len(self.edge_queries()),
        }
