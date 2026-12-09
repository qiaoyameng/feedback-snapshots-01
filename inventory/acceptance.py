"""Runnable acceptance scenario for the inventory contract.

``python -m inventory`` runs :func:`run_offline_acceptance`, which wires the
service to the deterministic in-memory read port and checks every promise in
the task statement:

1. exact total + first two pages from one proven version;
2. equal sort values no longer duplicate the first row on page two
   (and the legacy unstable pattern is shown to reproduce the bug);
3. a concurrent listing cannot mix an old total with new preview rows;
4. a genuinely empty shop is reported ``EMPTY`` with a real version, while
   the previously issued preview can still be reopened at its version;
5. missing evidence is a distinct ``EVIDENCE_UNAVAILABLE`` outcome and an
   expired issued version raises a typed error on reopen;
6. the unfiltered estimate keeps its approximate contract;
7. twenty narrow queries move under one fifth of the legacy whole-batch
   bytes and match the same-version full query item by item.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from inventory.benchmark import (
    ByteContractResult,
    check_preview_matches_same_version_full,
    run_byte_contract,
    seed_product_catalog,
)
from inventory.contract import ConsistencyStatus, EvidenceReason, VersionToken
from inventory.errors import ConsistencyEvidenceUnavailable, SnapshotVersionUnavailable
from inventory.legacy import legacy_paged_preview
from inventory.ports import InMemoryReadPort, ReadPort, SnapshotHandle
from inventory.service import InventoryService
from inventory.spec import store_filter

DEFAULT_ACCEPTANCE_DOCS = 20_000
DEFAULT_ACCEPTANCE_BODY_BYTES = 1_024


@dataclass
class Check:
    name: str
    passed: bool
    detail: str = ""

    def line(self) -> str:
        mark = "PASS" if self.passed else "FAIL"
        return f"[{mark}] {self.name}" + (f" — {self.detail}" if self.detail else "")


@dataclass
class AcceptanceReport:
    checks: list[Check] = field(default_factory=list)
    byte_contract: ByteContractResult | None = None

    @property
    def ok(self) -> bool:
        return all(check.passed for check in self.checks)

    def add(self, name: str, passed: bool, detail: str = "") -> Check:
        check = Check(name=name, passed=bool(passed), detail=detail)
        self.checks.append(check)
        return check


class _FaultyCountPort(ReadPort):
    """Decorator that turns the first count into a snapshot-evidence failure."""

    def __init__(
        self, inner: ReadPort, *, reason: EvidenceReason = EvidenceReason.SNAPSHOT_EXPIRED
    ) -> None:
        self._inner = inner
        self._reason = reason

    def open_snapshot(self) -> SnapshotHandle:
        return self._inner.open_snapshot()

    def open_version_snapshot(self, token: VersionToken) -> SnapshotHandle:
        return self._inner.open_version_snapshot(token)

    def close_snapshot(self, handle: SnapshotHandle) -> None:
        self._inner.close_snapshot(handle)

    def exact_count(self, spec: Any, handle: SnapshotHandle) -> Any:
        raise SnapshotVersionUnavailable(
            self._reason,
            "simulated loss of the consistent snapshot view",
            code=246 if self._reason is EvidenceReason.SNAPSHOT_EXPIRED else None,
            operation=spec.label,
        )

    def find_page(self, spec: Any, handle: SnapshotHandle) -> Any:
        return self._inner.find_page(spec, handle)

    def estimated_count(self) -> Any:
        return self._inner.estimated_count()

    def legacy_count(self, query: dict[str, Any]) -> int:
        return self._inner.legacy_count(query)

    def legacy_find_all(self, query: dict[str, Any], sort: list[tuple[str, int]]) -> Any:
        return self._inner.legacy_find_all(query, sort)


def _tied_catalog() -> list[dict[str, Any]]:
    return [
        {
            "_id": f"tie-{index:02d}",
            "shop_id": "shop-tie",
            "title": f"同排序值商品 {index}",
            "sort_rank": 7,
            "price": 100 + index,
            "status": "on_sale",
            "body": "X" * 512,
        }
        for index in range(1, 7)
    ]


def run_offline_acceptance(
    *,
    benchmark_docs: int = DEFAULT_ACCEPTANCE_DOCS,
    body_bytes: int = DEFAULT_ACCEPTANCE_BODY_BYTES,
) -> AcceptanceReport:
    report = AcceptanceReport()

    # 1. Stable pagination with duplicated sort values.
    def story_tie_permuter(label: str, group: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # The legacy page-two execution observes the equal-rank group in a
        # different order whose skip window re-includes page one's first row.
        if label == "legacy-page-2" and len(group) == 6:
            order = ["tie-03", "tie-04", "tie-05", "tie-01", "tie-02", "tie-06"]
            by_id = {document["_id"]: document for document in group}
            return [by_id[doc_id] for doc_id in order]
        return group

    tie_port = InMemoryReadPort(
        _tied_catalog(),
        unstable_tie_order=True,
        tie_permuter=story_tie_permuter,
    )
    tie_service = InventoryService(tie_port, page_size=2, page_count=2)
    tie_snapshot = tie_service.load_store_preview("shop-tie")
    expected_tie_ids = ["tie-01", "tie-02", "tie-03", "tie-04"]
    actual_tie_ids = [item["_id"] for item in tie_snapshot.items]
    report.add(
        "stable compound sort removes cross-page duplication",
        tie_snapshot.status is ConsistencyStatus.CONSISTENT
        and tie_snapshot.total == 6
        and actual_tie_ids == expected_tie_ids
        and len(set(actual_tie_ids)) == len(actual_tie_ids),
        f"status={tie_snapshot.status.value} total={tie_snapshot.total} ids={actual_tie_ids}",
    )
    equivalence_ok, problems = check_preview_matches_same_version_full(
        tie_service, tie_port, "shop-tie"
    )
    report.add(
        "two preview pages equal same-version full query prefix",
        equivalence_ok,
        "; ".join(problems) or f"ids={actual_tie_ids}",
    )

    legacy_pages = legacy_paged_preview(tie_port, "shop-tie", page_size=2, page_count=2)
    legacy_ids = legacy_pages.ids
    legacy_page_two_ids = [item["_id"] for item in legacy_pages.pages[1]]
    report.add(
        "legacy single-key paging reproduces the page-two duplicate",
        len(legacy_ids) == 4 and len(set(legacy_ids)) < 4 and "tie-01" in legacy_page_two_ids,
        f"legacy page ids={legacy_ids} page2={legacy_page_two_ids}",
    )
    heavy_leaked = any("body" in item for page in tie_snapshot.pages for item in page.items)
    report.add(
        "narrow projection excludes the heavy body field",
        not heavy_leaked and all("body" not in item for item in tie_snapshot.items),
    )

    # 2. A listing inserted during the count read cannot mix versions.
    mix_port = InMemoryReadPort(
        [
            {"_id": f"mix-{index}", "shop_id": "shop-mix", "sort_rank": index, "body": "Y" * 64}
            for index in range(4)
        ]
    )
    inserted = {"done": False}

    def insert_on_count(label: str) -> None:
        if label == "exact-count" and not inserted["done"]:
            inserted["done"] = True
            mix_port.insert_one(
                {"_id": "mix-new", "shop_id": "shop-mix", "sort_rank": 99, "body": "Y" * 64}
            )

    mix_port.on_query = insert_on_count
    mix_service = InventoryService(mix_port, page_size=20, page_count=2)
    mix_snapshot = mix_service.load_store_preview("shop-mix")
    mix_handle = mix_snapshot.issued_handle
    report.add(
        "count+pages stay on one version despite a concurrent listing",
        mix_snapshot.status is ConsistencyStatus.CONSISTENT
        and mix_snapshot.total == 4
        and [item["_id"] for item in mix_snapshot.items]
        == [
            "mix-0",
            "mix-1",
            "mix-2",
            "mix-3",
        ],
        f"total={mix_snapshot.total} ids={[i['_id'] for i in mix_snapshot.items]}",
    )
    reopened_old = mix_service.reopen_preview(mix_handle, "shop-mix", page=1, page_size=20)
    report.add(
        "issued handle reopens the pre-listing version",
        [item["_id"] for item in reopened_old.items] == ["mix-0", "mix-1", "mix-2", "mix-3"],
        f"reopened={[i['_id'] for i in reopened_old.items]}",
    )
    mix_port.on_query = None
    second_snapshot = mix_service.load_store_preview("shop-mix")
    report.add(
        "the next issued version sees the new listing",
        second_snapshot.total == 5 and "mix-new" in [item["_id"] for item in second_snapshot.items],
        f"total={second_snapshot.total}",
    )

    # 3. Truly empty shop is a proven empty answer; old preview still reopens.
    empty_port = InMemoryReadPort(
        [
            {"_id": "empty-1", "shop_id": "shop-empty", "sort_rank": 1, "body": "Z" * 128},
            {"_id": "empty-2", "shop_id": "shop-empty", "sort_rank": 2, "body": "Z" * 128},
        ]
    )
    empty_service = InventoryService(empty_port, page_size=20, page_count=2)
    before = empty_service.load_store_preview("shop-empty")
    old_handle = before.issued_handle
    empty_port.delete_many(store_filter("shop-empty"))
    after = empty_service.load_store_preview("shop-empty")
    empty_page_sizes = [len(page.items) for page in after.pages]
    empty_detail = (
        f"status={after.status.value} total={after.total} "
        f"empty_pages={empty_page_sizes} handle={after.issued_handle}"
    )
    report.add(
        "deleted shop reads back as proven EMPTY, not stale preview",
        after.status is ConsistencyStatus.EMPTY
        and after.total == 0
        and len(after.pages) == 2
        and all(len(page.items) == 0 for page in after.pages)
        and after.version is not None
        and after.issued_handle != old_handle,
        empty_detail,
    )
    historical = empty_service.reopen_preview(old_handle, "shop-empty", page=1, page_size=20)
    report.add(
        "historical preview reopens at the issued version after emptying",
        [item["_id"] for item in historical.items] == ["empty-1", "empty-2"],
        f"historical={[i['_id'] for i in historical.items]}",
    )

    # 4. Missing evidence is distinguishable from a real empty result.
    faulty_service = InventoryService(_FaultyCountPort(InMemoryReadPort()))
    gap_snapshot = faulty_service.load_store_preview("shop-unknown")
    report.add(
        "evidence gap is tagged EVIDENCE_UNAVAILABLE with no partial result",
        gap_snapshot.status is ConsistencyStatus.EVIDENCE_UNAVAILABLE
        and gap_snapshot.total is None
        and gap_snapshot.pages == ()
        and gap_snapshot.evidence is not None
        and gap_snapshot.evidence.reason is EvidenceReason.SNAPSHOT_EXPIRED,
        f"gap={gap_snapshot.evidence.as_dict() if gap_snapshot.evidence else None}",
    )

    window_port = InMemoryReadPort(history_window=3)
    for index in range(10):
        window_port.insert_one(
            {"_id": f"win-{index}", "shop_id": "shop-window", "sort_rank": index}
        )
    old_token = VersionToken(sequence=1, origin="memory-mvcc")
    expired_raised = False
    expired_reason = None
    try:
        InventoryService(window_port).reopen_preview(old_token, "shop-window")
    except ConsistencyEvidenceUnavailable as exc:
        expired_raised = True
        expired_reason = exc.gap.reason
    report.add(
        "reopening an expired issued version raises typed evidence error",
        expired_raised and expired_reason is EvidenceReason.SNAPSHOT_EXPIRED,
        f"raised={expired_raised} reason={expired_reason}",
    )

    # 5. Unfiltered estimate keeps the loose metadata contract.
    estimate_port = InMemoryReadPort(
        [{"_id": i, "shop_id": f"shop-{i % 3}", "sort_rank": i} for i in range(100)]
    )
    estimate = InventoryService(estimate_port).estimate_catalog_total()
    report.add(
        "dashboard estimate uses unfiltered estimated count contract",
        estimate.estimated_total == 100
        and estimate.method == "estimated_document_count"
        and estimate.scope == "unfiltered"
        and "approximate" in estimate.contract,
        estimate.as_dict().__str__(),
    )

    # 6. Twenty narrow queries vs the legacy whole-batch byte volume.
    bench_port = InMemoryReadPort()
    seed_product_catalog(
        bench_port,
        shop_id="shop-bench",
        document_count=benchmark_docs,
        body_bytes=body_bytes,
    )
    byte_contract = run_byte_contract(bench_port, shop_id="shop-bench", narrow_query_count=20)
    report.byte_contract = byte_contract
    report.add(
        "twenty narrow queries match same-version full query item by item",
        byte_contract.ids_match_same_version_full and byte_contract.items_match_same_version_full,
        f"narrow_rows={len(byte_contract.narrow_ids)} full_rows={len(byte_contract.full_ids)}",
    )
    report.add(
        "narrow read+decoded bytes are under one fifth of legacy full read",
        byte_contract.below_one_fifth and byte_contract.passed,
        "ratios="
        f"combined={byte_contract.ratio_read_and_decoded:.6f} "
        f"response={byte_contract.ratio_response:.6f} "
        f"decoded={byte_contract.ratio_decoded:.6f} "
        f"narrow={byte_contract.narrow_report.read_and_decoded_bytes}B "
        f"legacy={byte_contract.baseline.read_and_decoded_bytes}B",
    )

    return report


def format_report(report: AcceptanceReport) -> str:
    lines = ["Inventory contract acceptance", "=" * 40]
    lines.extend(check.line() for check in report.checks)
    if report.byte_contract is not None:
        contract = report.byte_contract
        lines.append("-" * 40)
        lines.append(
            f"catalog docs={contract.total} narrow queries={contract.narrow_query_count} "
            f"page_size={contract.page_size}"
        )
        lines.append(
            f"narrow bytes: request={contract.narrow_report.request_bytes} "
            f"reply={contract.narrow_report.response_bytes} "
            f"decoded={contract.narrow_report.decoded_bytes}"
        )
        lines.append(
            f"legacy bytes: request={contract.baseline.request_bytes} "
            f"reply={contract.baseline.response_bytes} "
            f"decoded={contract.baseline.decoded_bytes}"
        )
        lines.append(f"ratio combined={contract.ratio_read_and_decoded:.6f} (threshold {0.2})")
    lines.append("=" * 40)
    lines.append("ALL CHECKS PASSED" if report.ok else "SOME CHECKS FAILED")
    return "\n".join(lines)


__all__ = [
    "AcceptanceReport",
    "Check",
    "format_report",
    "run_offline_acceptance",
]
