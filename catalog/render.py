"""Render immutable publications into verifiable HTML catalog pages."""

from __future__ import annotations

from decimal import Decimal
from html import escape
from typing import Sequence

import html5lib

from catalog.core import DayKind, Publication

_COLUMN_LABELS = {
    "formal": "正式价 (formal)",
    "trial": "试算价 (trial)",
}


def _adopted_marker(adopted_column: str, column: str) -> str:
    if adopted_column != column:
        return ""
    return ' <span class="adopted-marker" data-column="{0}">采用栏</span>'.format(
        escape(column)
    )


def render_page(publication: Publication) -> str:
    """Render one publication snapshot as an HTML page string.

    The page always prints both columns. Each row marks which column is the
    adopted one via a ``data-column`` attribute, and each row links the
    evidence (feed / signed correction) behind the formal value.
    """
    parts: list[str] = [
        "<!DOCTYPE html>",
        '<html lang="zh-CN">',
        "<head>",
        '<meta charset="utf-8">',
        f"<title>价格目录 {escape(publication.release_id)}</title>",
        "</head>",
        "<body>",
        f'<h1 data-release-id="{escape(publication.release_id)}">价格目录发布 '
        f"{escape(publication.release_id)}</h1>",
        f'<p class="meta" data-date="{publication.on_date.isoformat()}" '
        f'data-day-kind="{escape(publication.day_kind.value)}">'
        f"发布日期 {publication.on_date.isoformat()} · "
        f"{escape(publication.day_kind.value)}</p>",
        "<table>",
        "<thead>",
        "<tr>",
        "<th>品目</th>",
        '<th data-column="formal">正式价</th>',
        '<th data-column="trial">试算价</th>',
        "<th>采用栏</th>",
        "<th>依据</th>",
        "</tr>",
        "</thead>",
        "<tbody>",
    ]

    for row in publication.rows:
        formal_cell = (
            f'<td class="price formal" data-column="formal">{row.formal}'
            f'{_adopted_marker(row.adopted_column, "formal")}</td>'
        )
        trial_cell = (
            f'<td class="price trial" data-column="trial">{row.trial}'
            f'{_adopted_marker(row.adopted_column, "trial")}</td>'
        )
        evidence_bits = [
            f'<a class="evidence" data-evidence-kind="{escape(item.kind)}" '
            f'href="#evidence-{escape(item.ref_id)}">'
            f"{escape(item.kind)}:{escape(item.ref_id)}</a>"
            for item in row.evidence
        ]
        correction_attr = (
            f' data-correction="{escape(row.correction_id)}"'
            if row.correction_id
            else ""
        )
        parts.extend(
            [
                f'<tr class="catalog-row" data-code="{escape(row.code)}"{correction_attr}>',
                f'<th scope="row">{escape(row.code)}</th>',
                formal_cell,
                trial_cell,
                f'<td class="adopted-column" data-column="{escape(row.adopted_column)}">'
                f"{escape(_COLUMN_LABELS[row.adopted_column])}</td>",
                f'<td class="evidence-list">{" ".join(evidence_bits)}</td>',
                "</tr>",
            ]
        )

    parts.extend(["</tbody>", "</table>", "<section class=\"evidence\">"])
    for item in publication.evidence:
        parts.append(
            f'<p id="evidence-{escape(item.ref_id)}" '
            f'data-evidence-kind="{escape(item.kind)}">'
            f"<strong>{escape(item.kind)}:{escape(item.ref_id)}</strong> — "
            f"{escape(item.description)}</p>"
        )
    parts.extend(["</section>", "</body>", "</html>"])
    return "\n".join(parts)


def parse_page(html_text: str) -> dict:
    """Parse a rendered page with html5lib and extract auditable facts."""
    document = html5lib.parse(html_text)
    namespace = "{http://www.w3.org/1999/xhtml}"

    def find_text(element) -> str:
        return "".join(element.itertext()).strip()

    def price_text(element) -> Decimal:
        return Decimal(element.text.strip())

    heading = document.find(f".//{namespace}h1")
    release_id = heading.get("data-release-id") if heading is not None else None

    rows: dict[str, dict] = {}
    for tr in document.findall(f".//{namespace}tr[@data-code]"):
        code = tr.get("data-code")
        adopted_cell = tr.find(f".//{namespace}td[@class='adopted-column']")
        formal_cell = tr.find(f".//{namespace}td[@class='price formal']")
        trial_cell = tr.find(f".//{namespace}td[@class='price trial']")
        rows[code] = {
            "formal": price_text(formal_cell),
            "trial": price_text(trial_cell),
            "adopted_column": adopted_cell.get("data-column"),
            "correction": tr.get("data-correction"),
            "evidence": [
                anchor.get("href").removeprefix("#evidence-")
                for anchor in tr.findall(f".//{namespace}a[@class='evidence']")
            ],
        }

    evidence = {
        element.get("id").removeprefix("evidence-"): find_text(element)
        for element in document.findall(f".//{namespace}p[@data-evidence-kind]")
    }
    return {
        "release_id": release_id,
        "codes": tuple(rows),
        "rows": rows,
        "evidence": evidence,
    }


def render_history(publications: Sequence[Publication]) -> str:
    """Index page linking every release so historical pages stay openable."""
    parts = [
        "<!DOCTYPE html>",
        '<html lang="zh-CN">',
        "<head>",
        '<meta charset="utf-8">',
        "<title>价格目录发布历史</title>",
        "</head>",
        "<body>",
        "<h1>发布历史</h1>",
        '<ul class="release-index">',
    ]
    for publication in publications:
        parts.append(
            f'<li data-release-id="{escape(publication.release_id)}">'
            f'<a href="release-{escape(publication.release_id)}.html">'
            f"{escape(publication.release_id)}</a> "
            f"({publication.on_date.isoformat()} · "
            f"{escape(publication.day_kind.value)} · "
            f"{len(publication.rows)} 行)</li>"
        )
    parts.extend(["</ul>", "</body>", "</html>"])
    return "\n".join(parts)


def day_label(day_kind: DayKind) -> str:
    return "工作日" if day_kind is DayKind.WORKDAY else "周末"
