"""Local replay of the night-directory catalog ingestion narrative.

Run from the repository root:

    .venv/bin/python replay_catalog_ingest.py

It feeds a single supplier address with JSON and stop-gap HTML responses in
the order described for the nightly collection, then forces an east-zone
member conflict, confirms a numbered replacement, and finally reopens the
ingest mid-issue to prove accepted partitions are not collected twice while
missing partitions keep waiting.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from parsel.catalog_ingest import CatalogIngest

SOURCE_URL = "https://supplier.example/night/catalog"


def json_catalog(
    issue: str, ready: bool, partitions: list[str], catalog: list[dict]
) -> str:
    return json.dumps(
        {
            "issue": issue,
            "ready": ready,
            "partitions": partitions,
            "catalog": catalog,
        },
        ensure_ascii=False,
    )


def html_catalog(
    issue: str, ready: bool, partitions: list[str], sections: list[dict]
) -> str:
    list_items = "".join(
        f'<li data-partition="{name}">{name}</li>' for name in partitions
    )
    section_html = "".join(
        '<section class="partition" '
        f'data-partition="{section["partition"]}" '
        f'data-version="{section["version"]}" '
        f'data-ready="{str(section["ready"]).lower()}">'
        '<ul class="members">'
        + "".join(
            f'<li class="member" data-member="{member}"></li>'
            for member in section["members"]
        )
        + "</ul></section>"
        for section in sections
    )
    return (
        f'<article class="catalog" data-issue="{issue}" '
        f'data-ready="{str(ready).lower()}">'
        f'<ol class="partition-list">{list_items}</ol>{section_html}</article>'
    )


def entry(
    partition: str, version: int, ready: bool, members: list[str] | None = None
) -> dict:
    return {
        "partition": partition,
        "version": version,
        "ready": ready,
        "members": members or [],
    }


def show_step(title: str, result: object, ingest: CatalogIngest) -> None:
    print(f"\n== {title} ==")
    print(f"回执: {result.receipt.status.value}")  # type: ignore[attr-defined]
    if result.receipt.conflicts:  # type: ignore[attr-defined]
        print(f"隔离分区: {', '.join(result.receipt.conflicts)}")  # type: ignore[attr-defined]
    if result.published is not None:  # type: ignore[attr-defined]
        print("新出版:", describe_publication(result.published))  # type: ignore[attr-defined]
    external = ingest.publication
    print("对外目录:", describe_publication(external) if external else "无")
    for issue in ingest.issues:
        snapshot = ingest.snapshot(issue)
        statuses = ", ".join(
            f"{part.partition}={part.status.value}" for part in snapshot.partitions
        )
        print(
            f"期次 {issue} 候出版: {'就绪' if snapshot.complete else '未集齐'} ({statuses})"
        )


def describe_publication(publication: object) -> str:
    parts = []
    for part in publication.partitions:  # type: ignore[attr-defined]
        refs = "; ".join(
            f"{ref.format.value}@{ref.source_url}" for ref in part.representations
        )
        parts.append(
            f"{part.partition}(v{part.version}, 成员={list(part.members) or '空'}, 证据: {refs})"
        )
    return f"期次 {publication.issue}: " + " | ".join(parts)  # type: ignore[attr-defined]


def show_evidence(ingest: CatalogIngest, issue: str, partition: str) -> None:
    declarations = ingest.evidence(issue, partition)
    print(f"  证据 {issue}/{partition} 共 {len(declarations)} 份:")
    for decl in declarations:
        print(
            f"    - {decl.format.value} v{decl.version} ready={decl.ready} "
            f"成员={list(decl.members) or '空'} 来源={decl.source_url}"
        )


def main() -> None:
    ingest = CatalogIngest()

    old_full_html = html_catalog(
        "9",
        True,
        ["east", "west"],
        [entry("east", 1, True, ["old-east"]), entry("west", 1, True, ["old-west"])],
    )
    next_east_json = json_catalog(
        "10", False, ["east", "west"], [entry("east", 2, True, ["new-east"])]
    )
    west_preparing_json = json_catalog(
        "10", False, ["east", "west"], [entry("west", 2, False)]
    )
    west_empty_html = html_catalog(
        "10", True, ["east", "west"], [entry("west", 2, True)]
    )

    show_step(
        "1. 重放旧的完整 HTML（第 9 期）",
        ingest.receive(old_full_html, SOURCE_URL),
        ingest,
    )
    show_step(
        "2. 下一期 JSON，仅含东区内容（第 10 期）",
        ingest.receive(next_east_json, SOURCE_URL),
        ingest,
    )
    show_step(
        "3. 西区准备中 JSON（无 ready）",
        ingest.receive(west_preparing_json, SOURCE_URL),
        ingest,
    )
    show_step(
        "4. 实际西区空 HTML（ready 且无成员）",
        ingest.receive(west_empty_html, SOURCE_URL),
        ingest,
    )
    show_step(
        "5. 最后迟到的旧响应（第 9 期重放）",
        ingest.receive(old_full_html, SOURCE_URL),
        ingest,
    )
    late_preparing = ingest.receive(west_preparing_json, SOURCE_URL)
    print(
        "\n迟到的准备中响应回执:",
        late_preparing.receipt.status.value,
        "（不撤掉第 10 期西区已验就绪，对外目录仍为",
        ingest.publication.issue,
        "）",
    )

    print("\n== 6. 东区两个表示给出不同成员 ==")
    conflict_ingest = CatalogIngest()
    east_json = json_catalog(
        "10", True, ["east", "west"], [entry("east", 3, True, ["member-a"])]
    )
    east_html = html_catalog(
        "10", True, ["east", "west"], [entry("east", 3, True, ["member-b"])]
    )
    show_step(
        "6a. 东区 JSON v3 成员 member-a",
        conflict_ingest.receive(east_json, SOURCE_URL),
        conflict_ingest,
    )
    show_step(
        "6b. 东区 HTML v3 成员 member-b（同版本不同成员）",
        conflict_ingest.receive(east_html, SOURCE_URL),
        conflict_ingest,
    )
    print("  隔离区保留两份来件:")
    for decl in conflict_ingest.conflict_evidence("10", "east"):
        print(
            f"    - {decl.format.value} v{decl.version} 成员={list(decl.members)} "
            f"来源={decl.source_url}"
        )
    print("  西区仍未集齐，整期不出版:", conflict_ingest.publication is None)

    print("\n== 7. 供方用新序号 v4 更正 ==")
    replacement = json_catalog(
        "10", True, ["east", "west"], [entry("east", 4, True, ["member-c"])]
    )
    show_step(
        "7a. 东区 JSON v4 替件",
        conflict_ingest.receive(replacement, SOURCE_URL),
        conflict_ingest,
    )
    show_evidence(conflict_ingest, "10", "east")
    duplicate = conflict_ingest.receive(replacement, SOURCE_URL)
    print(
        "7b. 重复同一表示回执:",
        duplicate.receipt.status.value,
        "（只添回执，证据份数不增）",
    )
    show_evidence(conflict_ingest, "10", "east")

    print("\n== 8. 中途重开：只收到东区后持久化并重建 ==")
    mid = CatalogIngest()
    mid.receive(next_east_json, SOURCE_URL)
    with tempfile.TemporaryDirectory() as tmpdir:
        state_path = Path(tmpdir) / "catalog_state.json"
        state_path.write_text(json.dumps(mid.to_dict(), ensure_ascii=False))
        reopened = CatalogIngest.from_dict(json.loads(state_path.read_text()))

    print("  重建后东区状态:", reopened.snapshot("10").partitions[0].status.value)
    print("  重建后西区状态:", reopened.snapshot("10").partitions[1].status.value)
    repeat = reopened.receive(next_east_json, SOURCE_URL)
    print("  重开后重投已接受的东区:", repeat.receipt.status.value, "（不能重收）")
    finish = reopened.receive(west_empty_html, SOURCE_URL)
    print(
        "  继续待取的西区收到就绪空分区:",
        finish.receipt.status.value,
        "-> 出版",
        finish.published.issue if finish.published else None,
    )
    print("  最终对外目录:", describe_publication(reopened.publication))

    print("\n全部步骤完成。")


if __name__ == "__main__":
    main()
