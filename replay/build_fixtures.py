"""Generate the frozen offline scenario for GSB1109-PERSONAL-62813.

The prompt supplies the facts (old A split into A1/A2, B moving address only,
A1 records already in the warehouse, A2 checkpointed at page 2, B complete) but
no data files. This builder materializes those facts as a deterministic
two-version supplier index/site tree and the local ledger used by the replay.

Run: .venv/bin/python replay/build_fixtures.py
"""

from __future__ import annotations

import html
import json
import sys
from pathlib import Path
from urllib.parse import urlparse

REPLAY_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(REPLAY_ROOT))

from region_replay.model import record_sha256  # noqa: E402

REPLAY_NOW = "2026-12-07T03:10:00+08:00"
OLD_FETCHED_AT = "2026-11-28T09:12:00+08:00"
A2_P1_FETCHED_AT = "2026-12-06T14:05:00+08:00"
A2_P2_FETCHED_AT = "2026-12-06T14:21:00+08:00"

HOST_CURRENT = "catalog.gsb62813.test"
HOST_OLD_B = "catalog-old.gsb62813.test"

V1_INDEX_URL = f"https://{HOST_CURRENT}/v1/index.html"
V2_INDEX_URL = f"https://{HOST_CURRENT}/v2/index.html"

V1_A_PAGE_URLS = {page: f"https://{HOST_CURRENT}/v1/A/page-{page}.html" for page in (1, 2)}
V1_B_PAGE_URLS = {
    page: f"https://{HOST_OLD_B}/regions/B/pages/page-{page}.html" for page in (1, 2)
}
V2_A1_PAGE_URLS = {page: f"https://{HOST_CURRENT}/v2/A1/page-{page}.html" for page in (1, 2)}
V2_A2_PAGE_URLS = {page: f"https://{HOST_CURRENT}/v2/A2/page-{page}.html" for page in (1, 2, 3)}
V2_B_PAGE_URLS = {page: f"https://{HOST_CURRENT}/v2/B/page-{page}.html" for page in (1, 2)}


def a_record(number: int) -> tuple[str, str, str, str]:
    record_id = f"A-{number:04d}"
    title = f"A 区档案 {record_id}"
    body = (
        f"地区索引离线重放样本记录 {record_id}：稳定记录号在 A 区分拆前后保持不变，"
        "新版归属按索引声明的分区范围核对。"
    )
    return record_id, title, body, record_sha256(record_id, title, body)


def b_record(number: int) -> tuple[str, str, str, str]:
    record_id = f"B-{number:04d}"
    title = f"B 区档案 {record_id}"
    body = f"B 区换址离线重放样本记录 {record_id}：入口地址变更，记录内容与指纹不变。"
    return record_id, title, body, record_sha256(record_id, title, body)


def a_page_records(start: int, end: int) -> list[tuple[str, str, str, str]]:
    return [a_record(number) for number in range(start, end + 1)]


def b_page_records(start: int, end: int) -> list[tuple[str, str, str, str]]:
    return [b_record(number) for number in range(start, end + 1)]


def write_url_file(site_root: Path, url: str, content: str) -> Path:
    parsed = urlparse(url)
    target = site_root / parsed.hostname / parsed.path.lstrip("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def render_index(*, title: str, catalog: str, source_url: str, entries: list[dict]) -> str:
    items: list[str] = []
    for entry in entries:
        items.append(
            '    <li class="region" '
            f'data-region="{entry["region"]}" data-catalog="{catalog}" '
            f'data-range-start="{entry["start"]}" data-range-end="{entry["end"]}" '
            f'data-pages="{entry["pages"]}" data-page-size="{entry["size"]}">\n'
            f'      <a class="region-link" href="{html.escape(entry["href"], quote=True)}">'
            f'{html.escape(entry["text"])}</a>\n'
            f'      <span class="scope">声明范围 {entry["start"]}–{entry["end"]} · '
            f"每页 {entry['size']} 条 · 共 {entry['pages']} 页</span>\n"
            "    </li>"
        )
    return (
        "<!doctype html>\n"
        '<html lang="zh-CN">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        f"<title>{html.escape(title)}</title>\n"
        "</head>\n"
        "<body>\n"
        f"<header><h1>{html.escape(title)}</h1>"
        f'<p class="catalog-meta">catalog={catalog} source={html.escape(source_url)}</p></header>\n'
        '<ul id="region-list" class="regions">\n'
        + "\n".join(items)
        + "\n</ul>\n</body>\n</html>\n"
    )


def render_page(
    *,
    catalog: str,
    region: str,
    page: int,
    total_pages: int,
    records: list[tuple[str, str, str, str]],
    prev_href: str | None = None,
    next_href: str | None = None,
    note: str = "",
) -> str:
    rows: list[str] = []
    for record_id, title, body, sha in records:
        rows.append(
            f'      <tr data-record-id="{record_id}" data-sha256="{sha}">\n'
            f'        <td class="c-id">{record_id}</td>\n'
            f'        <td class="c-title">{html.escape(title)}</td>\n'
            f'        <td class="c-body">{html.escape(body)}</td>\n'
            "      </tr>"
        )
    if prev_href:
        prev = f'<a class="pager-prev" rel="prev" href="{html.escape(prev_href, quote=True)}">上一页</a>'
    else:
        prev = '<span class="pager-prev disabled">上一页</span>'
    if next_href:
        next_link = f'<a class="pager-next" rel="next" href="{html.escape(next_href, quote=True)}">下一页</a>'
    else:
        next_link = '<span class="pager-next disabled">下一页</span>'
    note_html = f'<p class="page-note">{html.escape(note)}</p>\n' if note else ""
    return (
        "<!doctype html>\n"
        '<html lang="zh-CN">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        f"<title>{html.escape(region)} 第 {page} 页</title>\n"
        "</head>\n"
        "<body>\n"
        f"{note_html}"
        f'<nav class="pager" data-catalog="{catalog}" data-region="{region}" '
        f'data-page="{page}" data-total-pages="{total_pages}">\n'
        f"  {prev}\n"
        f'  <span class="current">第 {page} / {total_pages} 页</span>\n'
        f"  {next_link}\n"
        "</nav>\n"
        '<table class="records">\n'
        "<thead><tr><th>record_id</th><th>title</th><th>body</th></tr></thead>\n"
        "<tbody>\n"
        + "\n".join(rows)
        + "\n</tbody>\n</table>\n</body>\n</html>\n"
    )


def build_ledger() -> dict:
    warehouse: dict[str, dict[str, str]] = {}
    for number in range(1, 101):
        record_id, title, body, sha = a_record(number)
        warehouse[record_id] = {
            "record_id": record_id,
            "title": title,
            "body": body,
            "sha256": sha,
        }
    for number in range(1, 49):
        record_id, title, body, sha = b_record(number)
        warehouse[record_id] = {
            "record_id": record_id,
            "title": title,
            "body": body,
            "sha256": sha,
        }
    receipts = [
        {
            "receipt_id": "rcpt-v1-A-p1",
            "catalog": "v1",
            "region": "A",
            "page": 1,
            "url": V1_A_PAGE_URLS[1],
            "record_ids": [a_record(number)[0] for number in range(1, 61)],
            "fetched_at": OLD_FETCHED_AT,
            "note": "旧版目录 A 区第 1 页；改版前已发布并入库，记录号即新版 A1 声明范围。",
            "arrival": "normal",
        },
        {
            "receipt_id": "rcpt-v1-B-old-p1",
            "catalog": "v1",
            "region": "B",
            "page": 1,
            "url": V1_B_PAGE_URLS[1],
            "record_ids": [b_record(number)[0] for number in range(1, 25)],
            "fetched_at": OLD_FETCHED_AT,
            "note": "B 区旧地址第 1 页，已收齐。",
            "arrival": "normal",
        },
        {
            "receipt_id": "rcpt-v1-B-old-p2",
            "catalog": "v1",
            "region": "B",
            "page": 2,
            "url": V1_B_PAGE_URLS[2],
            "record_ids": [b_record(number)[0] for number in range(25, 49)],
            "fetched_at": OLD_FETCHED_AT,
            "note": "B 区旧地址第 2 页（末页），已收齐。",
            "arrival": "normal",
        },
        {
            "receipt_id": "rcpt-v2-A2-p1",
            "catalog": "v2",
            "region": "A2",
            "page": 1,
            "url": V2_A2_PAGE_URLS[1],
            "record_ids": [a_record(number)[0] for number in range(61, 81)],
            "fetched_at": A2_P1_FETCHED_AT,
            "note": "改版后按新索引为 A2 派发，第 1 页已入库。",
            "arrival": "normal",
        },
        {
            "receipt_id": "rcpt-v2-A2-p2",
            "catalog": "v2",
            "region": "A2",
            "page": 2,
            "url": V2_A2_PAGE_URLS[2],
            "record_ids": [a_record(number)[0] for number in range(81, 101)],
            "fetched_at": A2_P2_FETCHED_AT,
            "note": "A2 停在第二页后的最后成功回执；第 3 页（末页）未到。",
            "arrival": "normal",
        },
    ]
    return {
        "scenario": "GSB1109-PERSONAL-62813 offline replay checkpoint",
        "replay_now": REPLAY_NOW,
        "warehouse": warehouse,
        "receipts": receipts,
    }


def generate(fixtures_dir: Path) -> None:
    site_root = fixtures_dir / "site"
    state_dir = fixtures_dir / "state"
    site_root.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)

    v1_index = render_index(
        title="地区索引（旧版目录 v1 · 改版前）",
        catalog="v1",
        source_url=V1_INDEX_URL,
        entries=[
            {
                "region": "A",
                "text": "A 区",
                "href": V1_A_PAGE_URLS[1],
                "start": "A-0001",
                "end": "A-0120",
                "pages": 2,
                "size": 60,
            },
            {
                "region": "B",
                "text": "B 区（旧地址）",
                "href": V1_B_PAGE_URLS[1],
                "start": "B-0001",
                "end": "B-0048",
                "pages": 2,
                "size": 24,
            },
        ],
    )
    write_url_file(site_root, V1_INDEX_URL, v1_index)

    write_url_file(
        site_root,
        V1_A_PAGE_URLS[1],
        render_page(
            catalog="v1",
            region="A",
            page=1,
            total_pages=2,
            records=a_page_records(1, 60),
            next_href=V1_A_PAGE_URLS[2],
            note="旧版 A 区第 1 页：本地已有对应回执 rcpt-v1-A-p1。",
        ),
    )
    write_url_file(
        site_root,
        V1_A_PAGE_URLS[2],
        render_page(
            catalog="v1",
            region="A",
            page=2,
            total_pages=2,
            records=a_page_records(61, 120),
            prev_href=V1_A_PAGE_URLS[1],
            note="旧版 A 区第 2 页（旧目录末页）：改版中断前从未取回，仍作为已发布旧目录保留供对账。",
        ),
    )

    for page, start, end in ((1, 1, 24), (2, 25, 48)):
        write_url_file(
            site_root,
            V1_B_PAGE_URLS[page],
            render_page(
                catalog="v1",
                region="B",
                page=page,
                total_pages=2,
                records=b_page_records(start, end),
                prev_href=V1_B_PAGE_URLS[page - 1] if page > 1 else None,
                next_href=V1_B_PAGE_URLS[page + 1] if page < 2 else None,
                note="B 区旧地址页面；改版后仅入口地址变更，记录内容不变。",
            ),
        )

    v2_index = render_index(
        title="地区索引（新版目录 v2 · A 拆分 / B 换址）",
        catalog="v2",
        source_url=V2_INDEX_URL,
        entries=[
            {
                "region": "A1",
                "text": "A1 区（原 A 区前段，链接位置与旧 A 相同）",
                "href": V2_A1_PAGE_URLS[1],
                "start": "A-0001",
                "end": "A-0060",
                "pages": 2,
                "size": 30,
            },
            {
                "region": "A2",
                "text": "A2 区（原 A 区后段）",
                "href": V2_A2_PAGE_URLS[1],
                "start": "A-0061",
                "end": "A-0120",
                "pages": 3,
                "size": 20,
            },
            {
                "region": "B",
                "text": "B 区（新地址）",
                "href": V2_B_PAGE_URLS[1],
                "start": "B-0001",
                "end": "B-0048",
                "pages": 2,
                "size": 24,
            },
        ],
    )
    write_url_file(site_root, V2_INDEX_URL, v2_index)

    for page, start, end in ((1, 1, 30), (2, 31, 60)):
        write_url_file(
            site_root,
            V2_A1_PAGE_URLS[page],
            render_page(
                catalog="v2",
                region="A1",
                page=page,
                total_pages=2,
                records=a_page_records(start, end),
                prev_href=V2_A1_PAGE_URLS[page - 1] if page > 1 else None,
                next_href=V2_A1_PAGE_URLS[page + 1] if page < 2 else None,
                note="新版 A1 分页；记录范围与旧版 A 第 1 页已入库记录重合。",
            ),
        )

    for page, start, end in ((1, 61, 80), (2, 81, 100), (3, 101, 120)):
        note = (
            "新版 A2 第 3 页（末页）：离线重放中该响应被脚本延迟到达。"
            if page == 3
            else f"新版 A2 第 {page} 页：本地已有成功回执。"
        )
        write_url_file(
            site_root,
            V2_A2_PAGE_URLS[page],
            render_page(
                catalog="v2",
                region="A2",
                page=page,
                total_pages=3,
                records=a_page_records(start, end),
                prev_href=V2_A2_PAGE_URLS[page - 1] if page > 1 else None,
                next_href=V2_A2_PAGE_URLS[page + 1] if page < 3 else None,
                note=note,
            ),
        )

    for page, start, end in ((1, 1, 24), (2, 25, 48)):
        write_url_file(
            site_root,
            V2_B_PAGE_URLS[page],
            render_page(
                catalog="v2",
                region="B",
                page=page,
                total_pages=2,
                records=b_page_records(start, end),
                prev_href=V2_B_PAGE_URLS[page - 1] if page > 1 else None,
                next_href=V2_B_PAGE_URLS[page + 1] if page < 2 else None,
                note="B 区新地址页面；记录集合与指纹同旧地址逐字一致。",
            ),
        )

    ledger = build_ledger()
    (state_dir / "ledger.json").write_text(
        json.dumps(ledger, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def main() -> None:
    fixtures_dir = REPLAY_ROOT / "fixtures"
    generate(fixtures_dir)
    files = sorted(path for path in fixtures_dir.rglob("*") if path.is_file())
    print(f"generated {len(files)} fixture files under {fixtures_dir}")


if __name__ == "__main__":
    main()
