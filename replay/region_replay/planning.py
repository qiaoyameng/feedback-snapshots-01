"""Declared-range lineage, coverage reconciliation, and deliberately naive planners."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .model import (
    Decision,
    IndexDoc,
    Ledger,
    PageDoc,
    RegionDecl,
    Task,
    id_range,
    range_label,
)
from .parsing import parse_page
from .transport import OfflineTransport


def page_url(region: RegionDecl, page: int) -> str:
    if page == 1:
        return region.href
    directory = region.href.rsplit("/", 1)[0]
    return f"{directory}/page-{page}.html"


@dataclass
class SplitLineage:
    old_catalog: str
    old_region: str
    old_range: str
    children: list[RegionDecl]
    disjoint: bool
    partition_exact: bool


@dataclass
class MoveLineage:
    old_catalog: str
    old_region: str
    new_catalog: str
    new_region: str
    range_start: str
    range_end: str
    old_first_url: str
    new_first_url: str
    url_changed: bool


@dataclass
class Lineage:
    splits: list[SplitLineage] = field(default_factory=list)
    moves: list[MoveLineage] = field(default_factory=list)

    def find_new_region(self, catalog: str, region: str) -> tuple[str, object]:
        for split in self.splits:
            for child in split.children:
                if child.catalog == catalog and child.region == region:
                    return "split_child", split
        for move in self.moves:
            if move.new_catalog == catalog and move.new_region == region:
                return "address_move", move
        raise KeyError(f"new region {catalog}/{region} has no declared lineage")


def derive_lineage(old_index: IndexDoc, new_index: IndexDoc) -> Lineage:
    lineage = Lineage()
    claimed: set[tuple[str, str]] = set()
    for old_region in old_index.regions:
        old_ids = set(old_region.all_ids())
        overlapping = [
            new_region
            for new_region in new_index.regions
            if set(new_region.all_ids()) & old_ids
        ]
        if not overlapping:
            raise ValueError(f"old region {old_region.catalog}/{old_region.region} has no successor")
        union_ids: set[str] = set()
        for new_region in overlapping:
            union_ids.update(new_region.all_ids())
            claimed.add((new_region.catalog, new_region.region))
        disjoint = all(
            not (set(left.all_ids()) & set(right.all_ids()))
            for index, left in enumerate(overlapping)
            for right in overlapping[index + 1 :]
        )
        partition_exact = union_ids == old_ids
        if len(overlapping) > 1 or overlapping[0].region != old_region.region:
            lineage.splits.append(
                SplitLineage(
                    old_catalog=old_region.catalog,
                    old_region=old_region.region,
                    old_range=range_label(old_region.range_start, old_region.range_end),
                    children=overlapping,
                    disjoint=disjoint,
                    partition_exact=partition_exact,
                )
            )
        else:
            successor = overlapping[0]
            lineage.moves.append(
                MoveLineage(
                    old_catalog=old_region.catalog,
                    old_region=old_region.region,
                    new_catalog=successor.catalog,
                    new_region=successor.region,
                    range_start=successor.range_start,
                    range_end=successor.range_end,
                    old_first_url=old_region.href,
                    new_first_url=successor.href,
                    url_changed=old_region.href != successor.href,
                )
            )
    unclaimed = [
        region
        for region in new_index.regions
        if (region.catalog, region.region) not in claimed
    ]
    if unclaimed:
        names = ", ".join(f"{r.catalog}/{r.region}" for r in unclaimed)
        raise ValueError(f"new index declares regions with no old-catalog ancestor: {names}")
    for split in lineage.splits:
        if not (split.disjoint and split.partition_exact):
            raise ValueError(
                f"split {split.old_region} is not an exact disjoint partition of declared ranges"
            )
    return lineage


@dataclass
class Plan:
    name: str
    decisions: list[Decision]
    tasks: list[Task]

    @property
    def dispatch_task_ids(self) -> list[str]:
        return [task.task_id for task in self.tasks]


def build_correct_plan(new_index: IndexDoc, ledger: Ledger, lineage: Lineage) -> Plan:
    decisions: list[Decision] = []
    tasks: list[Task] = []
    for region in new_index.regions:
        kind, link = lineage.find_new_region(region.catalog, region.region)
        for page in range(1, region.pages + 1):
            expected = region.page_ids(page)
            url = page_url(region, page)
            direct = ledger.direct_receipt(region.catalog, region.region, page)
            if direct is not None and direct.record_ids == expected:
                decisions.append(
                    Decision(
                        catalog=region.catalog,
                        region=region.region,
                        page=page,
                        url=url,
                        expected_ids=expected,
                        status="covered_receipt",
                        evidence=(
                            f"本地回执 {direct.receipt_id} 已收 {len(expected)} 条，"
                            f"ID 序列与 {region.region} 第 {page} 页声明分页完全一致"
                        ),
                    )
                )
                continue
            missing = [record_id for record_id in expected if not ledger.has_record(record_id)]
            if not missing:
                covering = ledger.receipts_containing(expected)
                sources = ", ".join(
                    f"{receipt.receipt_id}({receipt.catalog}/{receipt.region}#p{receipt.page})"
                    for receipt, _ in covering
                )
                if kind == "split_child":
                    split = link
                    evidence = (
                        f"声明范围 {range_label(region.range_start, region.range_end)} 是旧版 "
                        f"{split.old_catalog}/{split.old_region} 范围 {split.old_range} 的拆分分片；"
                        f"本页 {len(expected)} 条记录已在库，旧账来源 {sources}，"
                        "按声明分区范围与旧目录对账承接，不重新下载"
                    )
                    status = "covered_reconciled_split"
                else:
                    move = link
                    evidence = (
                        f"区域 {region.region} 仅更换地址：旧地址 {move.old_first_url} 与新地址 "
                        f"{move.new_first_url} 指向同一声明范围 "
                        f"{range_label(move.range_start, move.range_end)}；"
                        f"本页 {len(expected)} 条记录已在库，来源 {sources}，"
                        "换址不构成内容变化，登记地址别名后承接"
                    )
                    status = "covered_alias_move"
                decisions.append(
                    Decision(
                        catalog=region.catalog,
                        region=region.region,
                        page=page,
                        url=url,
                        expected_ids=expected,
                        status=status,
                        evidence=evidence,
                    )
                )
                continue
            task_id = f"T-{region.catalog}-{region.region}-p{page}"
            task = Task(
                task_id=task_id,
                catalog=region.catalog,
                region=region.region,
                page=page,
                total_pages=region.pages,
                url=url,
                expected_ids=expected,
                reason=(
                    f"新索引声明 {region.region} 第 {page}/{region.pages} 页范围 "
                    f"{range_label(expected[0], expected[-1])} 共 {len(expected)} 条；"
                    f"本地仓库缺少 {len(missing)} 条（{range_label(missing[0], missing[-1])}），"
                    "无任何回执覆盖，必须重新发出下载任务"
                ),
            )
            tasks.append(task)
            decisions.append(
                Decision(
                    catalog=region.catalog,
                    region=region.region,
                    page=page,
                    url=url,
                    expected_ids=expected,
                    status="dispatch",
                    evidence=task.reason,
                    task_id=task.task_id,
                )
            )
    return Plan(name="range_and_content_reconciliation", decisions=decisions, tasks=tasks)


@dataclass
class AccountPageView:
    catalog: str
    region: str
    page: int
    expected_ids: list[str]
    direct_receipt_id: str | None
    cross_coverage: list[dict[str, str]]
    missing_ids: list[str]


def build_old_account_view(old_index: IndexDoc, ledger: Ledger) -> list[AccountPageView]:
    views: list[AccountPageView] = []
    for region in old_index.regions:
        for page in range(1, region.pages + 1):
            expected = region.page_ids(page)
            direct = ledger.direct_receipt(region.catalog, region.region, page)
            covering = ledger.receipts_containing(expected)
            cross_coverage = [
                {
                    "receipt_id": receipt.receipt_id,
                    "account": f"{receipt.catalog}/{receipt.region}#p{receipt.page}",
                    "held": f"{held[0]}..{held[-1]}" if len(held) > 1 else held[0],
                    "held_count": str(len(held)),
                }
                for receipt, held in covering
            ]
            missing = [record_id for record_id in expected if not ledger.has_record(record_id)]
            views.append(
                AccountPageView(
                    catalog=region.catalog,
                    region=region.region,
                    page=page,
                    expected_ids=expected,
                    direct_receipt_id=direct.receipt_id if direct else None,
                    cross_coverage=cross_coverage,
                    missing_ids=missing,
                )
            )
    return views


def naive_position_plan(old_index: IndexDoc, new_index: IndexDoc) -> Plan:
    old_by_position = {region.position: region for region in old_index.regions}
    decisions: list[Decision] = []
    tasks: list[Task] = []
    for region in new_index.regions:
        peer = old_by_position.get(region.position)
        for page in range(1, region.pages + 1):
            expected = region.page_ids(page)
            url = page_url(region, page)
            if peer is None:
                task_id = f"NAIVE-POS-{region.region}-p{page}"
                task = Task(
                    task_id=task_id,
                    catalog=region.catalog,
                    region=region.region,
                    page=page,
                    total_pages=region.pages,
                    url=url,
                    expected_ids=expected,
                    reason=f"新索引第 {region.position} 个链接在旧索引同位置不存在，按全新区域派发",
                )
                tasks.append(task)
                decisions.append(
                    Decision(
                        catalog=region.catalog,
                        region=region.region,
                        page=page,
                        url=url,
                        expected_ids=expected,
                        status="dispatch_position_new",
                        evidence=task.reason,
                        task_id=task_id,
                    )
                )
            else:
                decisions.append(
                    Decision(
                        catalog=region.catalog,
                        region=region.region,
                        page=page,
                        url=url,
                        expected_ids=expected,
                        status="covered_position_reuse",
                        evidence=(
                            f"新链接位于列表第 {region.position} 位，与旧版 {peer.region} "
                            f"（旧声明范围 {peer.range_start}..{peer.range_end}）位置相同；"
                            "按链接位置直接复用缩小前覆盖，跳过本页"
                        ),
                    )
                )
    return Plan(name="naive_link_position", decisions=decisions, tasks=tasks)


def naive_url_plan(new_index: IndexDoc, ledger: Ledger) -> Plan:
    known_urls = {receipt.url for receipt in ledger.receipts}
    decisions: list[Decision] = []
    tasks: list[Task] = []
    for region in new_index.regions:
        for page in range(1, region.pages + 1):
            expected = region.page_ids(page)
            url = page_url(region, page)
            if url in known_urls:
                decisions.append(
                    Decision(
                        catalog=region.catalog,
                        region=region.region,
                        page=page,
                        url=url,
                        expected_ids=expected,
                        status="covered_same_url",
                        evidence="回执中存在完全相同的 URL，按 URL 身份跳过",
                    )
                )
                continue
            task_id = f"NAIVE-URL-{region.region}-p{page}"
            task = Task(
                task_id=task_id,
                catalog=region.catalog,
                region=region.region,
                page=page,
                total_pages=region.pages,
                url=url,
                expected_ids=expected,
                reason="新地址未出现在任何历史回执 URL 中，按新内容重新派发",
            )
            tasks.append(task)
            decisions.append(
                Decision(
                    catalog=region.catalog,
                    region=region.region,
                    page=page,
                    url=url,
                    expected_ids=expected,
                    status="dispatch_url_unknown",
                    evidence=task.reason,
                    task_id=task_id,
                )
            )
    return Plan(name="naive_url_identity", decisions=decisions, tasks=tasks)


def collect_index_pages(transport: OfflineTransport, index: IndexDoc) -> dict[str, PageDoc]:
    pages: dict[str, PageDoc] = {}
    for region in index.regions:
        for page in range(1, region.pages + 1):
            url = page_url(region, page)
            response = transport.fetch(url)
            pages[url] = parse_page(response.html, url)
    return pages


def compare_record_fingerprints(pages_a: dict[str, PageDoc], pages_b: dict[str, PageDoc]) -> dict[str, str]:
    fingerprints_a: dict[str, str] = {}
    for page in pages_a.values():
        for row in page.rows:
            if row.record_id in fingerprints_a and fingerprints_a[row.record_id] != row.sha256:
                raise ValueError(f"duplicate id {row.record_id} with conflicting hash in side A")
            fingerprints_a[row.record_id] = row.sha256
    fingerprints_b: dict[str, str] = {}
    for page in pages_b.values():
        for row in page.rows:
            fingerprints_b[row.record_id] = row.sha256
    if set(fingerprints_a) != set(fingerprints_b):
        missing_in_b = sorted(set(fingerprints_a) - set(fingerprints_b))
        missing_in_a = sorted(set(fingerprints_b) - set(fingerprints_a))
        raise ValueError(
            f"record set mismatch: only A={missing_in_a[:5]} only B={missing_in_b[:5]}"
        )
    for record_id, sha in fingerprints_a.items():
        if sha != fingerprints_b[record_id]:
            raise ValueError(f"content hash changed for {record_id} across versions")
    return fingerprints_a
