"""Version-evidence edge cases for the service orchestration."""

from __future__ import annotations

from typing import Any

import pytest

from inventory.contract import ConsistencyStatus, VersionToken
from inventory.ports import InMemoryReadPort, ReadResult
from inventory.service import InventoryService

pytestmark = pytest.mark.default


class LateProofPort(InMemoryReadPort):
    """Count reply carries no version proof; the first page reply does."""

    def exact_count(self, spec: Any, handle: Any) -> ReadResult[int]:
        result = super().exact_count(spec, handle)
        return ReadResult(
            value=result.value,
            version=VersionToken(origin="server-unresolved"),
            bytes=result.bytes,
        )


def test_service_adopts_proof_from_first_page_when_count_has_none() -> None:
    port = LateProofPort(
        [
            {"_id": "a", "shop_id": "s", "sort_rank": 1, "body": "x"},
            {"_id": "b", "shop_id": "s", "sort_rank": 2, "body": "y"},
        ]
    )
    service = InventoryService(port, page_size=10)

    snapshot = service.load_store_preview("s", page_count=1)

    assert snapshot.status is ConsistencyStatus.CONSISTENT
    assert snapshot.total == 2
    assert snapshot.version is not None and snapshot.version.is_proven()
    assert snapshot.issued_handle is not None
    assert [item["_id"] for item in snapshot.items] == ["a", "b"]


def test_unproven_tokens_do_not_falsely_match() -> None:
    assert not VersionToken(origin="none").same_version(VersionToken(sequence=1))
    assert VersionToken(sequence=1).same_version(VersionToken(sequence=1))
    assert not VersionToken(sequence=1).same_version(VersionToken(sequence=2))
