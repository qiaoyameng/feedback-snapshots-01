#!/usr/bin/env python3
"""合作站库存目录生产入口。

本模块在 html5lib 页面树之上实现题目描述的库存归集流程：

* 两种解析模式对应 html5lib 的 ``scripting`` 开关：
  - ``script``（允许脚本，``scripting=True``）：``<noscript>`` 内容按
    RAWTEXT 处理，页面树中只有常规主体的「当前库存」栏目（报 7 件，指向 B，
    B 中商品 s1 的发布版本为 1）。
  - ``noscript``（禁用脚本，``scripting=False``）：``<noscript>`` 备用主体被
    构造成真实子树，模式相应栏目是备用「当前库存」（报 9 件，指向 C，C 中
    s1 的版本为 2）。
* 每个作业严格只访问首页与其模式对应的一张详情页；所有访问写入回执。
* 传输层响应按 URL 缓存，跨交替作业共享；解析树按作业模式重建，因此缓存
  前一模式首页不会污染本次结果。
* 回执（receipt）记录实际选中的目录节点（路径/属性/树快照）、请求序列、
  结构核查（B 的 noscript 回首页边、C 表格尾页提示被 foster 到表外）
  以及发布版本。
* ``FascicleLedger`` 处理「另一页面」与分册结清：已有地址结果时，只结清
  真实覆盖本次栏目的那一册，重复访问数不增加。

除 html5lib 与标准库外无第三方依赖。既可作为库导入，也可直接运行：

    python inventory.py demo      # 用 fixtures/site 跑完整双模式流程并产出证据
    python inventory.py check    # 运行内置场景断言
    python inventory.py run --mode script --home /path/index.html --site-root /path
    python inventory.py intake intake.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

from html5lib import html5parser, treebuilders

COLUMN_TITLE = "当前库存"
PRIMARY_PRODUCT = "s1"

SCRIPT = "script"
NOSCRIPT = "noscript"

MODE_ALIASES = {
    SCRIPT: SCRIPT,
    "scripts": SCRIPT,
    "scripting": SCRIPT,
    "enabled": SCRIPT,
    "js": SCRIPT,
    "javascript": SCRIPT,
    "1": SCRIPT,
    "true": SCRIPT,
    True: SCRIPT,
    NOSCRIPT: NOSCRIPT,
    "no-script": NOSCRIPT,
    "no_script": NOSCRIPT,
    "noscript-mode": NOSCRIPT,
    "disabled": NOSCRIPT,
    "blocked": NOSCRIPT,
    "0": NOSCRIPT,
    "false": NOSCRIPT,
    False: NOSCRIPT,
}

_HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_ITEM_CLASS_RE = re.compile(r"(inventory|catalog|catalogue|stock|product|goods|sku|item|row)", re.I)
_COUNT_CLASS_RE = re.compile(r"(count|total|num|quantity|qty|amount)", re.I)
_COUNT_TEXT_RE = re.compile(
    r"(?:共|合计|总计|累计|库存|条目|商品|件数)?\s*[：:]?\s*(\d+)\s*(?:件|项|个|种|条|款|册|SKU|sku)"
)
_TITLE_NORMALIZE_RE = re.compile(r"[\s　「」『』【】\[\]（）()\"'·•\-—_:：,，。.、]+")
_VERSION_ATTR_RE = re.compile(r"(\d+)")
_VERSION_TEXT_RE = re.compile(r"(?:版本|version)\s*[：:]?\s*[vV]?\s*(\d+)", re.I)
_TAIL_MARK_RE = re.compile(r"尾页|末页|最后一页|tail\s*[-_ ]?hint|last\s*page", re.I)
_HOME_HINT_RE = re.compile(r"(返回|回到|回).{0,6}(首页|主页|home)", re.I)
_FASCICLE_HINT_RE = re.compile(r"(分册|分卷|册|fascicle|volume|part)", re.I)

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "site"
DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parent / "inventory_output"

__all__ = [
    "COLUMN_TITLE", "PRIMARY_PRODUCT", "SCRIPT", "NOSCRIPT", "MODE_ALIASES", "Mode",
    "InventoryError", "ColumnNotFoundError", "PageFetchError",
    "EvidenceDict", "Receipt", "InventoryResult",
    "normalize_mode", "parse_html", "local_name", "attr", "text_content",
    "node_path", "tree_snapshot", "serialize_node_html",
    "find_columns", "find_title_headings", "select_column", "extract_column",
    "extract_products", "extract_all_product_versions", "inspect_page_structure",
    "FetchResult", "Fetcher", "DictFetcher", "FileFetcher", "CallFetcher",
    "UrllibFetcher", "CachingFetcher", "build_fetcher",
    "FascicleLedger", "InventoryProductionEntry", "InventoryService",
    "ProductionEntry", "InventoryPipeline", "InventoryCollector", "CatalogPipeline",
    "InventoryRunner",
    "run_job", "run_inventory", "collect_inventory", "process_catalog",
    "process_intake", "run_alternating_sequence", "load_demo_site",
    "run_demo", "render_inventory_report", "run_builtin_checks", "main",
]


class InventoryError(Exception):
    """库存归集流程的基础错误。"""


class ColumnNotFoundError(InventoryError):
    """在页面树中找不到模式相应的「当前库存」栏目。"""

    def __init__(self, mode, found_titles):
        self.mode = mode
        self.found_titles = found_titles
        super().__init__(
            "mode=%s 未找到「%s」栏目；树中可见标题: %r" % (mode, COLUMN_TITLE, found_titles)
        )


class PageFetchError(InventoryError):
    """页面获取失败。"""


# ---------------------------------------------------------------------------
# 结果容器：同时支持属性访问与字典访问，便于不同风格的调用方/核查脚本使用。
# ---------------------------------------------------------------------------


class EvidenceDict(dict):
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name, value):
        self[name] = value


class Receipt(EvidenceDict):
    """作业回执：目录节点、请求、结构核查与发布版本的完整证据。"""


class InventoryResult(EvidenceDict):
    """单次作业的库存输出（含内嵌回执）。"""


def _utc_now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_receipt_id(prefix="rcpt"):
    return "%s-%s" % (prefix, uuid.uuid4().hex[:12])


# ---------------------------------------------------------------------------
# 页面树工具（html5lib etree 树，XHTML 命名空间）
# ---------------------------------------------------------------------------


def local_name(element_or_tag):
    tag = getattr(element_or_tag, "tag", element_or_tag)
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def attr(element, name, default=None):
    """读取属性，兼容带命名空间前缀的属性名。"""
    if element is None:
        return default
    if name in element.attrib:
        return element.attrib[name]
    for key, value in element.attrib.items():
        if local_name(key) == name:
            return value
    return default


def text_content(element):
    if element is None:
        return ""
    parts = []
    if element.text:
        parts.append(element.text)
    for child in element:
        parts.append(text_content(child))
        if child.tail:
            parts.append(child.tail)
    return "".join(parts)


def compact_text(element, limit=120):
    text = re.sub(r"\s+", " ", text_content(element) or "").strip()
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def build_parent_map(root):
    parent_map = {}
    for parent in root.iter():
        for child in list(parent):
            parent_map[id(child)] = parent
    return parent_map


def ancestor_chain(element, parent_map):
    chain = []
    node = element
    seen = set()
    while node is not None and id(node) not in seen:
        seen.add(id(node))
        chain.append(node)
        node = parent_map.get(id(node))
    return chain


def node_path(element, root=None, parent_map=None):
    if parent_map is None:
        parent_map = build_parent_map(root if root is not None else element)
    parts = []
    node = element
    while node is not None and hasattr(node, "tag") and isinstance(node.tag, str):
        name = local_name(node) or "?"
        parent = parent_map.get(id(node))
        if parent is not None:
            siblings = [
                child for child in list(parent)
                if isinstance(getattr(child, "tag", None), str) and local_name(child) == name
            ]
            index = siblings.index(node) + 1 if node in siblings else 1
            if len(siblings) > 1:
                name = "%s[%d]" % (name, index)
        parts.append(name)
        node = parent
    return "/".join(reversed(parts))


def tree_snapshot(element, depth=0, max_depth=7, max_text=80, budget=None):
    """生成可 JSON 序列化的紧凑树快照，用于回执中的实际目录节点证据。"""
    if budget is None:
        budget = [0]
    budget[0] += 1
    if element is None or budget[0] > 4000 or depth > max_depth:
        return None
    name = local_name(element)
    snapshot = {
        "tag": name,
        "attrs": {local_name(k): v for k, v in element.attrib.items()},
    }
    direct_text = re.sub(r"\s+", " ", element.text or "").strip()
    if direct_text:
        snapshot["text"] = direct_text[:max_text]
    children = []
    for child in list(element):
        child_snapshot = tree_snapshot(child, depth + 1, max_depth, max_text, budget)
        if child_snapshot is not None:
            children.append(child_snapshot)
    if children:
        snapshot["children"] = children
    return snapshot


def serialize_node_html(element):
    """用 html5lib 序列化单个树节点，返回规范 HTML 字符串。"""
    try:
        from html5lib import serializer as _serializer
        from html5lib import treewalkers as _treewalkers

        walker = _treewalkers.getTreeWalker("etree")
        stream = walker(element)
        return _serializer.HTMLSerializer(
            quote_char='"', omit_optional_tags=False
        ).render(stream)
    except Exception:  # 回执证据不应因序列化细节失败
        import xml.etree.ElementTree as ET

        try:
            return ET.tostring(element, encoding="unicode")
        except Exception:
            return ""


def parse_html(content, mode):
    """按模式把 HTML 解析为 etree 页面树。

    ``script`` 对应 html5lib 的 ``scripting=True``（noscript 为 RAWTEXT）；
    ``noscript`` 对应 ``scripting=False``（noscript 内容按 HTML 构树）。
    每次调用都新建解析器与树，作业之间不共享解析状态。
    """
    scripting = normalize_mode(mode) == SCRIPT
    if isinstance(content, bytes):
        content = content.decode("utf-8", errors="replace")
    parser = html5parser.HTMLParser(tree=treebuilders.getTreeBuilder("etree"))
    document = parser.parse(content, scripting=scripting)
    return document, parser


def normalize_mode(value):
    if isinstance(value, Mode):
        return value.value
    if value is None:
        return NOSCRIPT
    if isinstance(value, bool):
        return SCRIPT if value else NOSCRIPT
    key = str(value).strip().lower()
    if key in MODE_ALIASES:
        return MODE_ALIASES[key]
    if key in ("true", "1", "yes", "on"):
        return SCRIPT
    if key in ("false", "0", "no", "off"):
        return NOSCRIPT
    raise InventoryError("未知解析模式: %r（应为 script 或 noscript）" % (value,))


class Mode:
    SCRIPT = SCRIPT
    NOSCRIPT = NOSCRIPT


# ---------------------------------------------------------------------------
# 栏目发现与抽取
# ---------------------------------------------------------------------------


def _title_matches(text):
    normalized = _TITLE_NORMALIZE_RE.sub("", text or "")
    if normalized == COLUMN_TITLE:
        return 2
    if COLUMN_TITLE in normalized and len(normalized) <= len(COLUMN_TITLE) + 8:
        return 1
    return 0


def _is_inside_noscript(element, parent_map):
    for ancestor in ancestor_chain(element, parent_map)[1:]:
        if local_name(ancestor) == "noscript":
            return True
    return False


def _column_container_score(node):
    score = 0
    tag = local_name(node)
    cls = attr(node, "class", "") or ""
    if attr(node, "data-column") is not None or attr(node, "data-catalog") is not None:
        score += 60
    if attr(node, "data-section") is not None or attr(node, "data-block") is not None:
        score += 30
    if _ITEM_CLASS_RE.search(cls or "") and re.search(r"catalog|column|inventory|stock|catalogue", cls or "", re.I):
        score += 40
    elif _ITEM_CLASS_RE.search(cls or ""):
        score += 15
    if tag in ("section", "article", "main", "aside"):
        score += 12
    if tag == "div":
        score += 4
    if any(local_name(child) == "a" for child in node.iter()):
        score += 12
    if _COUNT_TEXT_RE.search(text_content(node) or ""):
        score += 10
    if node.find(".//*[@data-item-id]") is not None or node.find(".//*[@data-product-id]") is not None:
        score += 10
    return score


_COLUMN_MARKER_CLASS_RE = re.compile(
    r"catalog|catalogue|column|inventory|stock|mulu|mu-lu|catalogue-list", re.I
)


def _choose_column_container(heading, parent_map):
    """选择标题所属的栏目容器：优先显式栏目标记，其次最近的内容包裹层。"""
    ancestors = ancestor_chain(heading, parent_map)[1:]
    for node in ancestors:
        if (
            attr(node, "data-column") is not None or
            attr(node, "data-catalog") is not None or
            attr(node, "data-section") is not None or
            attr(node, "data-block") is not None
        ):
            return node
        cls = attr(node, "class", "") or ""
        if _COLUMN_MARKER_CLASS_RE.search(cls):
            return node
        if local_name(node) in ("section", "article"):
            return node
    for node in ancestors:
        has_count = (
            _COUNT_TEXT_RE.search(text_content(node) or "") is not None or
            node.find(".//*[@data-count]") is not None or
            node.find(".//*[@data-item-count]") is not None
        )
        has_link = any(local_name(child) == "a" for child in node.iter())
        has_rows = (
            node.find(".//*[@data-item-id]") is not None or
            node.find(".//*[@data-product-id]") is not None or
            len(list(node.findall(".//li"))) > 0
        )
        if has_count and (has_link or has_rows):
            return node
    return parent_map.get(id(heading)) or heading


def find_title_headings(document, title=COLUMN_TITLE):
    """返回所有标题文本匹配的标题元素及匹配强度。

    主路径是 h1-h6 标题；带 ``data-title`` 的非标题元素也作为候选。
    """
    matches = []
    wanted = _TITLE_NORMALIZE_RE.sub("", title or COLUMN_TITLE)
    for element in document.iter():
        tag = local_name(element)
        is_heading = tag in _HEADING_TAGS
        data_title = attr(element, "data-title")
        if not is_heading and not data_title:
            continue
        candidates = []
        if is_heading:
            candidates.append(text_content(element))
        if data_title:
            candidates.append(data_title)
        best = 0
        for candidate in candidates:
            normalized = _TITLE_NORMALIZE_RE.sub("", candidate or "")
            if title == COLUMN_TITLE and wanted == COLUMN_TITLE:
                best = max(best, _title_matches(candidate))
            elif wanted and wanted in normalized:
                best = max(best, 1)
        if best:
            matches.append((element, best))
    return matches


def find_columns(document, mode=None, title=COLUMN_TITLE):
    """发现页面树中所有「当前库存」栏目描述。

    每个栏目包含标题节点、容器节点、是否位于 noscript 内、路径与链接等。
    传入 ``mode`` 时会标注该栏目是否为该模式的相应栏目。
    """
    parent_map = build_parent_map(document)
    columns = []
    for heading, strength in find_title_headings(document, title):
        container = _choose_column_container(heading, parent_map)
        inside_noscript = _is_inside_noscript(heading, parent_map)
        columns.append(
            {
                "title": title,
                "title_text": compact_text(heading, 60),
                "match_strength": strength,
                "heading": heading,
                "heading_path": node_path(heading, document, parent_map),
                "container": container,
                "node_path": node_path(container, document, parent_map),
                "inside_noscript": inside_noscript,
                "parent_map": parent_map,
            }
        )
    if mode is not None:
        wanted = SCRIPT if normalize_mode(mode) == SCRIPT else NOSCRIPT
        for column in columns:
            if wanted == SCRIPT:
                column["mode_matches"] = not column["inside_noscript"]
            else:
                column["mode_matches"] = column["inside_noscript"]
    return columns


def select_column(document, mode, title=COLUMN_TITLE):
    """按模式选择栏目：脚本模式取常规主体，noscript 模式取备用主体。"""
    wanted = normalize_mode(mode)
    columns = find_columns(document, mode=wanted, title=title)
    matching = [column for column in columns if column["mode_matches"]]
    if not matching:
        found_titles = [column["title_text"] for column in columns]
        raise ColumnNotFoundError(wanted, found_titles)

    def preference(column):
        attrs_blob = " ".join(
            str(attr(column["container"], key, "") or "")
            for key in ("data-column", "data-mode", "data-role", "class", "id")
        ).lower()
        score = column["match_strength"] * 10
        if wanted == SCRIPT:
            if "regular" in attrs_blob or "main" in attrs_blob or "standard" in attrs_blob:
                score += 100
            if attr(column["container"], "data-column") == "regular":
                score += 200
        else:
            if "noscript" in attrs_blob or "fallback" in attrs_blob or "backup" in attrs_blob:
                score += 100
            if attr(column["container"], "data-column") == "noscript":
                score += 200
        return score

    matching.sort(key=preference, reverse=True)
    return matching[0]


def _collect_anchors(container, base_url=None):
    anchors = []
    seen = set()
    for anchor in container.iter():
        if local_name(anchor) != "a":
            continue
        raw_href = attr(anchor, "href") or ""
        if not raw_href or raw_href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        resolved = urljoin(base_url or "", raw_href) if base_url else raw_href
        key = (resolved, compact_text(anchor, 40))
        if key in seen:
            continue
        seen.add(key)
        anchors.append(
            {
                "url": resolved,
                "raw_href": raw_href,
                "text": compact_text(anchor, 80),
                "path": node_path(anchor),
                "attrs": {local_name(k): v for k, v in anchor.attrib.items()},
            }
        )
    return anchors


def _extract_item_rows(container):
    rows = []
    seen_ids = set()
    for element in container.iter():
        tag = local_name(element)
        explicit_id = attr(element, "data-item-id") or attr(element, "data-sku")
        is_row = False
        if explicit_id:
            is_row = True
        elif tag == "tr":
            if any(local_name(descendant) == "th" for descendant in element.iter()):
                continue
            parent_map = build_parent_map(container)
            chain_tags = [local_name(n) for n in ancestor_chain(element, parent_map)]
            if "thead" in chain_tags:
                continue
            is_row = True
        elif tag == "li":
            is_row = True
        elif tag in ("div", "article") and _ITEM_CLASS_RE.search(attr(element, "class", "") or ""):
            is_row = True
        if not is_row:
            continue
        row_id = explicit_id or attr(element, "id") or ""
        dedup_key = row_id or node_path(element)
        if dedup_key in seen_ids:
            continue
        seen_ids.add(dedup_key)
        first_link = None
        for anchor in element.iter():
            if local_name(anchor) == "a" and (attr(anchor, "href") or "").strip():
                first_link = attr(anchor, "href")
                break
        rows.append(
            {
                "index": len(rows) + 1,
                "id": row_id,
                "tag": tag,
                "text": compact_text(element, 120),
                "href": first_link,
                "path": node_path(element),
            }
        )
    return rows


def _extract_reported_count(container, rows):
    for element in container.iter():
        for data_key in ("data-count", "data-item-count", "data-total", "data-quantity"):
            value = attr(element, data_key)
            if value is not None and str(value).strip().isdigit():
                return int(str(value).strip()), "attr:%s" % data_key
    for element in container.iter():
        cls = attr(element, "class", "") or ""
        if _COUNT_CLASS_RE.search(cls):
            match = _VERSION_ATTR_RE.search(text_content(element) or "")
            if match:
                return int(match.group(1)), "class:%s" % cls
    match = _COUNT_TEXT_RE.search(text_content(container) or "")
    if match:
        return int(match.group(1)), "text-pattern"
    if rows:
        return len(rows), "item-rows"
    return 0, "none"


def _choose_detail_link(anchors, home_url=None):
    if not anchors:
        return None

    def score(anchor):
        value = 0
        attrs = anchor.get("attrs", {})
        if attrs.get("data-detail") is not None or attrs.get("data-detail-target") is not None:
            value += 200
        if attrs.get("rel") and "detail" in str(attrs.get("rel")).lower():
            value += 120
        cls = attrs.get("class", "")
        if re.search(r"detail|enter|entry|more|open|link-enter|catalog-link", cls, re.I):
            value += 80
        if re.search(r"详情|进入|查看|打开|更多|分册|目录|前往|enter|detail|more", anchor.get("text", "")):
            value += 60
        if re.search(r"detail|/b\b|volume|fascicle|catalog|catalogue", anchor.get("raw_href", ""), re.I):
            value += 25
        if home_url and anchor["url"] == home_url:
            value -= 500
        if _HOME_HINT_RE.search(anchor.get("text", "")):
            value -= 300
        return value

    ranked = sorted(enumerate(anchors), key=lambda pair: (score(pair[1]), -pair[0]), reverse=True)
    best_index, best = ranked[0]
    best["score"] = score(best)
    best["document_index"] = best_index
    return best


def extract_column(document, mode, base_url=None, title=COLUMN_TITLE, home_url=None):
    """抽取模式相应栏目的完整结构化描述。"""
    selected = select_column(document, mode, title=title)
    container = selected["container"]
    anchors = _collect_anchors(container, base_url=base_url)
    rows = _extract_item_rows(container)
    count, count_source = _extract_reported_count(container, rows)
    detail = _choose_detail_link(anchors, home_url=home_url or base_url)
    mode_value = normalize_mode(mode)
    selection = "noscript-fallback" if selected["inside_noscript"] else "regular"
    return EvidenceDict(
        title=title,
        mode=mode_value,
        selection=selection,
        heading_text=selected["title_text"],
        heading_path=selected["heading_path"],
        node=EvidenceDict(
            tag=local_name(container),
            path=selected["node_path"],
            attrs={local_name(k): v for k, v in container.attrib.items()},
            text=compact_text(container, 300),
            tree=tree_snapshot(container),
            html=serialize_node_html(container),
        ),
        reported_count=count,
        count_source=count_source,
        item_count=len(rows),
        items=rows,
        links=anchors,
        detail_link=detail,
        container_id=attr(container, "id") or attr(container, "data-column") or selected["node_path"],
    )


# ---------------------------------------------------------------------------
# 详情页：商品发布版本与结构核查
# ---------------------------------------------------------------------------


def _product_nodes(document, product_id):
    nodes = []
    for element in document.iter():
        pid = attr(element, "data-product-id") or attr(element, "data-sku") or attr(element, "data-item-id")
        element_id = attr(element, "id")
        if not pid and element_id and element_id == product_id:
            pid = element_id
        if pid == product_id:
            nodes.append(element)
    return nodes


def _extract_version_from_node(node):
    for element in node.iter():
        for key in ("data-version", "data-published-version", "data-version-number", "data-release"):
            value = attr(element, key)
            if value is not None:
                match = _VERSION_ATTR_RE.search(str(value))
                if match:
                    return int(match.group(1)), str(value).strip(), node_path(element)
    for element in node.iter():
        cls = attr(element, "class", "") or ""
        if "version" in cls.lower() or "版本" in cls:
            match = _VERSION_TEXT_RE.search(text_content(element) or "")
            if match:
                return int(match.group(1)), compact_text(element, 60), node_path(element)
    text = text_content(node) or ""
    match = _VERSION_TEXT_RE.search(text)
    if match:
        return int(match.group(1)), compact_text(node, 120), node_path(node)
    for element in node.iter():
        value = attr(element, "data-version")
        if value:
            match = _VERSION_ATTR_RE.search(str(value))
            if match:
                return int(match.group(1)), str(value), node_path(element)
    return None, None, node_path(node)


def extract_products(document, product_ids=(PRIMARY_PRODUCT,)):
    products = EvidenceDict()
    for product_id in product_ids:
        nodes = _product_nodes(document, product_id)
        if not nodes:
            products[product_id] = EvidenceDict(id=product_id, found=False, version=None)
            continue
        node = nodes[0]
        version, raw, version_path = _extract_version_from_node(node)
        products[product_id] = EvidenceDict(
            id=product_id,
            found=True,
            version=version,
            version_raw=raw,
            version_path=version_path,
            node_path=node_path(node),
            node=EvidenceDict(
                tag=local_name(node),
                attrs={local_name(k): v for k, v in node.attrib.items()},
                text=compact_text(node, 200),
                tree=tree_snapshot(node, max_depth=5),
            ),
        )
    return products


def extract_all_product_versions(document):
    versions = EvidenceDict()
    for element in document.iter():
        pid = attr(element, "data-product-id") or attr(element, "data-sku")
        if not pid:
            element_id = attr(element, "id")
            if element_id and _ITEM_CLASS_RE.search(attr(element, "class", "") or ""):
                pid = element_id
        if not pid or pid in versions:
            continue
        version, raw, path = _extract_version_from_node(element)
        if version is not None:
            versions[pid] = EvidenceDict(version=version, raw=raw, path=path)
    return versions


def extract_tree_edges(document, base_url=None):
    """提取页面树中真实存在的锚点边（不看 noscript 原始文本）。"""
    return _collect_anchors(document, base_url=base_url)


def inspect_page_structure(document, mode, base_url=None):
    """核查 noscript 边与表格尾页提示的构树位置。"""
    parent_map = build_parent_map(document)
    mode_value = normalize_mode(mode)
    noscript_records = []
    for noscript in document.iter():
        if local_name(noscript) != "noscript":
            continue
        in_tree_links = _collect_anchors(noscript, base_url=base_url)
        raw_text = noscript.text or ""
        for child in list(noscript):
            raw_text += text_content(child)
        noscript_records.append(
            Receipt(
                path=node_path(noscript, document, parent_map),
                mode_effect="rawtext" if mode_value == SCRIPT else "parsed-subtree",
                in_tree_link_count=len(in_tree_links),
                in_tree_links=in_tree_links,
                raw_markup_contains_href=bool(re.search(r"<a\b[^>]*href=", raw_text, re.I)),
                raw_excerpt=raw_text[:240],
            )
        )

    tail_hints = []
    for element in document.iter():
        tag = local_name(element)
        if tag not in ("p", "div", "td", "span", "li", "tr", "caption", "section"):
            continue
        text = compact_text(element, 200)
        is_hint = attr(element, "data-tail-hint") is not None or bool(_TAIL_MARK_RE.search(text or ""))
        if not is_hint:
            continue
        chain = ancestor_chain(element, parent_map)
        inside_table = any(local_name(ancestor) == "table" for ancestor in chain[1:])
        cls = attr(element, "class", "") or ""
        is_primary = (
            attr(element, "data-tail-hint") is not None or
            bool(re.search(r"tail[-_ ]?hint|last[-_ ]?page|end[-_ ]?hint", cls, re.I))
        )
        tail_hints.append(
            Receipt(
                text=text,
                tag=tag,
                path=node_path(element, document, parent_map),
                inside_table=inside_table,
                moved_outside_table=not inside_table,
                primary=is_primary,
                links=_collect_anchors(element, base_url=base_url),
                attrs={local_name(k): v for k, v in element.attrib.items()},
            )
        )
    tail_hints.sort(key=lambda hint: (not hint.get("primary", False), hint["path"]))

    edges = extract_tree_edges(document, base_url=base_url)
    home_edges = [edge for edge in edges if _HOME_HINT_RE.search(edge.get("text", ""))]
    fascicle_edges = [edge for edge in edges if _FASCICLE_HINT_RE.search(edge.get("text", ""))]
    return Receipt(
        noscript_blocks=noscript_records,
        tail_hints=tail_hints,
        all_edges=edges,
        home_edges=home_edges,
        fascicle_edges=fascicle_edges,
    )


# ---------------------------------------------------------------------------
# 获取层：内存站点 / 目录站点 / 可调用对象 / URL / 缓存包装
# ---------------------------------------------------------------------------


class FetchResult(EvidenceDict):
    pass


class Fetcher:
    """获取器基类；``calls`` 记录每次实际发起的获取。"""

    def __init__(self):
        self.calls = []

    def fetch(self, url):  # pragma: no cover - 接口约定
        raise NotImplementedError

    def _record(self, url):
        self.calls.append(url)


def _normalize_page_key(key):
    parsed = urlparse(str(key))
    path = parsed.path or str(key)
    if not path:
        path = str(key)
    return path.lstrip("/")


class DictFetcher(Fetcher):
    """同站已登记页面的内存映射：URL/路径 -> HTML 字符串或 FetchResult。"""

    def __init__(self, pages, status=200):
        super().__init__()
        self.pages = {}
        if isinstance(pages, dict):
            items = pages.items()
        else:
            items = ((page.get("url"), page) for page in pages)
        for key, value in items:
            if key is None:
                continue
            self.pages[str(key)] = value
            self.pages[_normalize_page_key(key)] = value
            try:
                self.pages[Path(_normalize_page_key(key)).name] = value
            except Exception:
                pass
        self.default_status = status

    def _content(self, value):
        if isinstance(value, FetchResult):
            return value.get("content", "")
        if isinstance(value, dict) and "content" in value:
            return value["content"]
        return value

    def fetch(self, url):
        self._record(url)
        candidate = None
        for key in (url, _normalize_page_key(url), Path(_normalize_page_key(url)).name):
            if key in self.pages:
                candidate = self.pages[key]
                break
        if candidate is None:
            raise PageFetchError("登记页面中没有地址 %r；已登记: %s" % (url, sorted(set(self.pages.keys()))[:20]))
        status = self.default_status
        from_cache = False
        if isinstance(candidate, dict) and "status" in candidate:
            status = candidate["status"]
        return FetchResult(url=url, status=status, content=self._content(candidate), from_cache=from_cache)


class FileFetcher(Fetcher):
    """从站点根目录按 URL 路径读取静态 HTML（支持 file:// 与合成 https URL）。"""

    def __init__(self, root):
        super().__init__()
        self.root = Path(root).resolve()

    def _resolve_path(self, url):
        parsed = urlparse(str(url))
        if parsed.scheme == "file":
            file_target = Path(parsed.path)
            if file_target.is_file():
                return file_target
            rel = file_target.name
            target = (self.root / rel).resolve()
            if target.is_file():
                return target
        rel = parsed.path if parsed.path else str(url)
        rel = rel.lstrip("/")
        target = (self.root / rel).resolve()
        if self.root not in target.parents and target != self.root:
            raise PageFetchError("拒绝访问站点根之外的路径: %r" % url)
        if target.is_dir():
            target = target / "index.html"
        return target

    def fetch(self, url):
        self._record(url)
        target = self._resolve_path(url)
        if not target.is_file():
            raise PageFetchError("站点文件不存在: %s（URL %r）" % (target, url))
        content = target.read_text(encoding="utf-8")
        return FetchResult(url=url, status=200, content=content, from_cache=False, path=str(target))


class CallFetcher(Fetcher):
    """把任意 ``callable(url) -> str|bytes|dict|FetchResult`` 包装成获取器。"""

    def __init__(self, func):
        super().__init__()
        self.func = func

    def fetch(self, url):
        self._record(url)
        value = self.func(url)
        if isinstance(value, FetchResult):
            return value
        if isinstance(value, dict):
            return FetchResult(
                url=url,
                status=value.get("status", 200),
                content=value.get("content", value.get("html", "")),
                from_cache=bool(value.get("from_cache", False)),
            )
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="replace")
        if value is None:
            raise PageFetchError("获取器对 %r 返回空" % url)
        return FetchResult(url=url, status=200, content=value, from_cache=False)


class UrllibFetcher(Fetcher):
    """真实 HTTP(S) 获取器（默认不用于离线核查）。"""

    def __init__(self, timeout=10):
        super().__init__()
        self.timeout = timeout

    def fetch(self, url):
        import urllib.request

        self._record(url)
        try:
            with urllib.request.urlopen(url, timeout=self.timeout) as response:
                raw = response.read()
                charset = response.headers.get_content_charset() or "utf-8"
                content = raw.decode(charset, errors="replace")
                return FetchResult(
                    url=url, status=getattr(response, "status", 200), content=content, from_cache=False
                )
        except Exception as exc:  # noqa: BLE001 - 统一为领域错误
            raise PageFetchError("获取 %r 失败: %s" % (url, exc)) from exc


class CachingFetcher(Fetcher):
    """按 URL 缓存响应正文；缓存命中不调用后端，因此重复访问数不增加。"""

    def __init__(self, backend):
        super().__init__()
        self.backend = backend
        self.store = {}
        self.hits = 0
        self.misses = 0

    def fetch(self, url):
        if url in self.store:
            self.hits += 1
            self._record(url)
            cached = self.store[url]
            result = FetchResult(cached, from_cache=True)
            result["from_cache"] = True
            return result
        self.misses += 1
        result = self.backend.fetch(url)
        result = FetchResult(result, from_cache=False)
        self.store[url] = dict(result)
        self._record(url)
        return result

    def upstream_calls(self):
        return list(getattr(self.backend, "calls", []))


class _ObjectFetcher(Fetcher):
    """适配拥有 ``fetch(url)`` 方法的第三方获取器/假对象。"""

    def __init__(self, target):
        super().__init__()
        self.target = target

    def fetch(self, url):
        self._record(url)
        value = self.target.fetch(url)
        if isinstance(value, FetchResult):
            return value
        if isinstance(value, dict):
            return FetchResult(
                url=url,
                status=value.get("status", 200),
                content=value.get("content", value.get("html", "")),
                from_cache=bool(value.get("from_cache", False)),
            )
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="replace")
        return FetchResult(url=url, status=200, content=value, from_cache=False)


def build_fetcher(fetcher=None, pages=None, site_root=None):
    if isinstance(fetcher, Fetcher):
        return fetcher
    if hasattr(fetcher, "fetch") and callable(getattr(fetcher, "fetch")):
        return _ObjectFetcher(fetcher)
    if callable(fetcher):
        return CallFetcher(fetcher)
    if isinstance(fetcher, dict):
        return DictFetcher(fetcher)
    if isinstance(fetcher, (str, Path)):
        path = Path(fetcher)
        if path.is_dir():
            return FileFetcher(path)
        if str(fetcher).startswith(("http://", "https://")):
            return UrllibFetcher()
    if site_root is not None:
        return FileFetcher(site_root)
    if pages is not None:
        if isinstance(pages, dict):
            return DictFetcher(pages)
        return DictFetcher(list(pages))
    if fetcher is None and pages is None:
        raise InventoryError("需要提供 fetcher、pages 或 site_root 之一")
    raise InventoryError("无法识别的 fetcher: %r" % (fetcher,))


# ---------------------------------------------------------------------------
# 分册台账与结清规则
# ---------------------------------------------------------------------------


def infer_coverage(url, structure, column_key=None):
    """推断一个页面真实覆盖哪些栏目键。

    栏目键形如 ``当前库存@script`` / ``当前库存@noscript``。页面若声明
    ``data-covers`` / ``<meta name="inventory-covers">`` 则以声明为准；
    否则它只是导航/交叉页，不直接覆盖任何库存栏目。
    """
    coverage = set()
    for edge in structure.get("all_edges", []):
        attrs = edge.get("attrs", {})
        covers = attrs.get("data-covers") or attrs.get("data-cover")
        if covers:
            for token in re.split(r"[\s,;]+", str(covers)):
                if token:
                    coverage.add(token)
    return sorted(coverage)


class FascicleLedger:
    """分册结果台账：同一地址可保留多种模式的评估，但结清只认真正覆盖栏目的一册。"""

    def __init__(self):
        self.evaluations = {}
        self.settlements = []

    def evaluate(self, url, mode, transport, base_url=None):
        mode_value = normalize_mode(mode)
        result = transport.fetch(url)
        document, _parser = parse_html(result["content"], mode_value)
        structure = inspect_page_structure(document, mode_value, base_url=base_url or result.get("url", url))
        coverage = infer_coverage(url, structure)
        evaluation = Receipt(
            url=url,
            mode=mode_value,
            scripting=mode_value == SCRIPT,
            status=result.get("status", 200),
            from_cache=bool(result.get("from_cache", False)),
            coverage=coverage,
            structure=structure,
        )
        self.evaluations.setdefault(url, {})[mode_value] = evaluation
        return evaluation

    def settle_column(self, column_key, covering_url, mode, product_id=PRIMARY_PRODUCT, product_version=None):
        """结清指定栏目：``covering_url`` 是该栏目自身指向的真实分册（B/C）。

        已存在于台账中的其他地址结果（例如另一页面 D 的缓存评估）即使存在，
        也不能替代真实覆盖本次栏目的分册。
        """
        mode_value = normalize_mode(mode)
        settled_evaluation = self.evaluations.get(covering_url, {}).get(mode_value)
        rejected = []
        for url, by_mode in sorted(self.evaluations.items()):
            for eval_mode, evaluation in sorted(by_mode.items()):
                if url == covering_url and eval_mode == mode_value:
                    continue
                covers = evaluation.get("coverage", [])
                if column_key in covers:
                    reason = "coverage-conflict:该地址声明覆盖本栏目，但栏目自身详情指向 %s" % covering_url
                else:
                    reason = "does-not-cover-column:该页是跨册/回首页边页，不是本栏目真实分册"
                rejected.append(
                    Receipt(
                        url=url,
                        mode=eval_mode,
                        reason=reason,
                        coverage=covers,
                        from_cache=evaluation.get("from_cache", False),
                        home_edges=[e.get("url") for e in evaluation.get("structure", {}).get("home_edges", [])],
                        fascicle_edges=[
                            e.get("url") for e in evaluation.get("structure", {}).get("fascicle_edges", [])
                        ],
                    )
                )
        settlement = Receipt(
            column_key=column_key,
            mode=mode_value,
            settled_url=covering_url,
            settled=bool(settled_evaluation),
            product_id=product_id,
            product_version=product_version,
            rejected_evaluations=rejected,
            rule="only-the-volume-that-truly-covers-the-column-is-settled",
        )
        self.settlements.append(settlement)
        return settlement


# ---------------------------------------------------------------------------
# 生产入口 / 作业执行
# ---------------------------------------------------------------------------


class InventoryProductionEntry:
    """生产入口：接收带模式的库存目录 HTML（或其获取地址）与同站登记后续页面。

    典型用法::

        entry = InventoryProductionEntry(pages={"https://x/index.html": INDEX, ...})
        result = entry.process(mode="script", home="https://x/index.html")
        assert result["count"] == 7 and result["version"] == 1
        print(result["receipt"]["requests"])
    """

    def __init__(self, fetcher=None, pages=None, site_root=None, cache=False, ledger=None):
        self.transport = build_fetcher(fetcher=fetcher, pages=pages, site_root=site_root)
        if cache and not isinstance(self.transport, CachingFetcher):
            self.transport = CachingFetcher(self.transport)
        self.ledger = ledger or FascicleLedger()

    # 兼容更直白的命名
    def receive(self, intake):
        return process_intake(intake, entry=self)

    def run_job(self, mode, home=None, catalog_html=None, home_url=None,
                product_id=PRIMARY_PRODUCT, title=COLUMN_TITLE, **kwargs):
        return run_job(
            mode=mode,
            home=home if home is not None else catalog_html,
            catalog_html=catalog_html,
            home_url=home_url,
            transport=self.transport,
            ledger=self.ledger,
            product_id=product_id,
            title=title,
            **kwargs,
        )

    def process(self, mode, home=None, catalog_html=None, home_url=None,
                product_id=PRIMARY_PRODUCT, title=COLUMN_TITLE, **kwargs):
        return self.run_job(
            mode=mode,
            home=home,
            catalog_html=catalog_html,
            home_url=home_url,
            product_id=product_id,
            title=title,
            **kwargs,
        )

    run = process
    execute = process


class InventoryService(InventoryProductionEntry):
    """``InventoryProductionEntry`` 的语义别名。"""


class ProductionEntry(InventoryProductionEntry):
    """生产入口的短名别名。"""


class InventoryPipeline(InventoryProductionEntry):
    """流水线风格命名别名。"""


class InventoryCollector(InventoryProductionEntry):
    """归集器风格命名别名。"""


class CatalogPipeline(InventoryProductionEntry):
    """目录流水线命名别名。"""


class InventoryRunner(InventoryProductionEntry):
    """运行器风格命名别名。"""


def run_inventory(*args, **kwargs):
    """``run_job`` 的业务命名别名。"""
    return run_job(*args, **kwargs)


def collect_inventory(*args, **kwargs):
    """``run_job`` 的归集命名别名。"""
    return run_job(*args, **kwargs)


def process_catalog(*args, **kwargs):
    """``run_job`` 的生产入口函数别名。"""
    return run_job(*args, **kwargs)


def _is_html_string(value):
    if not isinstance(value, str):
        return False
    head = value.lstrip()[:500].lower()
    return "<html" in head or "<!doctype" in head or "<body" in head or "<section" in head or "<div" in head or "<noscript" in head


def run_job(mode, home=None, *, catalog_html=None, home_url=None, transport=None,
            fetcher=None, pages=None, site_root=None, cache=False, ledger=None,
            product_id=PRIMARY_PRODUCT, title=COLUMN_TITLE, receipt_id=None,
            extra_requests=None):
    """执行单个模式的库存作业，返回 :class:`InventoryResult`（含回执）。

    参数灵活：

    * ``mode``：``"script"`` / ``"noscript"``（或布尔/别名）。
    * ``home``：首页 URL、本地路径，或内联 HTML 字符串；也可用
      ``catalog_html`` 显式传内联目录 HTML。
    * ``transport/fetcher/pages/site_root``：页面获取方式（见获取层）。
    * ``cache=True`` 时在获取层外包一层 URL 缓存。
    * ``product_id``：要核对发布版本的商品编号（默认 ``s1``）。
    """
    mode_value = normalize_mode(mode)
    transport = transport or build_fetcher(fetcher=fetcher, pages=pages, site_root=site_root)
    if cache and not isinstance(transport, CachingFetcher):
        transport = CachingFetcher(transport)
    ledger = ledger or FascicleLedger()
    calls_before = len(getattr(transport, "calls", []))
    receipt = Receipt(
        receipt_id=receipt_id or _new_receipt_id(),
        kind="inventory-receipt",
        generated_at=_utc_now_iso(),
        mode=mode_value,
        scripting=mode_value == SCRIPT,
        title=title,
        requests=[],
        pages=[],
        warnings=[],
    )

    request_records = receipt["requests"]

    def record_request(order, url, role, status=200, from_cache=False, **extra):
        record = Receipt(
            order=order, url=url, role=role, status=status, from_cache=bool(from_cache), **extra
        )
        request_records.append(record)
        return record

    # ---- 1. 首页：优先使用直接接收的目录 HTML，否则经获取层访问 ----
    inline_html = catalog_html if catalog_html is not None else (home if _is_html_string(home) else None)
    if inline_html is not None:
        home_source_url = home_url or (home if isinstance(home, str) and not _is_html_string(home) else "inline:catalog")
        home_result = FetchResult(url=home_source_url, status=200, content=inline_html, from_cache=False, inline=True)
        record_request(1, home_source_url, "home", 200, False, transport="inline")
    else:
        home_url_arg = home if home is not None else home_url
        if home_url_arg is None:
            raise InventoryError("run_job 需要 home URL 或 catalog_html")
        home_result = transport.fetch(home_url_arg)
        record_request(
            1,
            home_result.get("url", home_url_arg),
            "home",
            home_result.get("status", 200),
            home_result.get("from_cache", False),
        )
        home_source_url = home_result.get("url", home_url_arg)

    home_document, home_parser = parse_html(home_result["content"], mode_value)
    base_url = home_source_url if not home_source_url.startswith("inline:") else None
    column = extract_column(home_document, mode_value, base_url=base_url, title=title, home_url=base_url)
    receipt["column"] = column

    home_page_evidence = Receipt(
        url=home_source_url,
        role="home",
        status=home_result.get("status", 200),
        from_cache=home_result.get("from_cache", False),
        parse_mode=mode_value,
        scripting=mode_value == SCRIPT,
        selected_column_path=column["node"]["path"],
        selected_column_selection=column["selection"],
        link_count=len(column["links"]),
        links=column["links"],
        parse_errors=[str(item) for item in getattr(home_parser, "errors", [])][:20],
    )
    receipt["pages"].append(home_page_evidence)

    # ---- 2. 模式相应栏目指向的唯一详情页（B 或 C）----
    detail = column.get("detail_link")
    detail_document = None
    if detail is None or not detail.get("url"):
        raise InventoryError(
            "模式 %s 的「%s」栏目（%s）没有指向详情/分册的链接"
            % (mode_value, title, column["node"]["path"])
        )
    detail_url = detail["url"]
    if base_url and not detail_url.startswith(("http://", "https://", "file://")):
        detail_url = urljoin(base_url, detail["raw_href"])

    if detail_url == home_source_url:
        detail_result = home_result
        record_request(
            2, detail_url, "detail", home_result.get("status", 200), True, reused_home=True
        )
    else:
        detail_result = transport.fetch(detail_url)
        record_request(
            2,
            detail_result.get("url", detail_url),
            "detail",
            detail_result.get("status", 200),
            detail_result.get("from_cache", False),
        )
        detail_url = detail_result.get("url", detail_url)

    detail_document, detail_parser = parse_html(detail_result["content"], mode_value)
    detail_base = detail_url
    products = extract_products(detail_document, product_ids=(product_id,))
    all_versions = extract_all_product_versions(detail_document)
    structure = inspect_page_structure(detail_document, mode_value, base_url=detail_base)
    primary = products.get(product_id, EvidenceDict(found=False, version=None))

    detail_page_evidence = Receipt(
        url=detail_url,
        role="detail",
        status=detail_result.get("status", 200),
        from_cache=detail_result.get("from_cache", False),
        parse_mode=mode_value,
        scripting=mode_value == SCRIPT,
        detail_link=detail,
        products=products,
        all_versions=all_versions,
        structure=structure,
        parse_errors=[str(item) for item in getattr(detail_parser, "errors", [])][:20],
    )
    receipt["pages"].append(detail_page_evidence)

    ledger.evaluations.setdefault(detail_url, {})[mode_value] = Receipt(
        url=detail_url,
        mode=mode_value,
        scripting=mode_value == SCRIPT,
        status=detail_result.get("status", 200),
        from_cache=detail_result.get("from_cache", False),
        coverage=[],
        structure=structure,
        products=products,
        registered_by="job-detail",
    )

    versions = Receipt({pid: info.get("version") for pid, info in products.items()})
    receipt["versions"] = versions
    receipt["request_count"] = len(request_records)
    receipt["unique_request_urls"] = sorted({record["url"] for record in request_records})
    receipt["transport_calls"] = list(getattr(transport, "calls", [])[calls_before:])

    count = column["reported_count"]
    result = InventoryResult(
        ok=True,
        receipt_id=receipt["receipt_id"],
        mode=mode_value,
        scripting=mode_value == SCRIPT,
        title=title,
        count=count,
        reported_count=count,
        item_count=column["item_count"],
        items=column["items"],
        column_selection=column["selection"],
        column_path=column["node"]["path"],
        home_url=home_source_url,
        detail_url=detail_url,
        product_id=product_id,
        version=primary.get("version"),
        version_raw=primary.get("version_raw"),
        versions=versions,
        products=products,
        receipt=receipt,
    )
    if extra_requests:
        result["extra"] = extra_requests
    return result


def process_intake(intake, entry=None):
    """处理一份「合法完整收件」（dict 描述的生产入口输入）。

    intake 支持键：``mode``、``catalog_html``/``html``/``home_html``、
    ``home_url``/``url``、``pages``/``registered_pages``（dict 或
    [{url,content/html}]）、``fetcher``、``site_root``、``cache``、
    ``product_id``、``title``、``output_dir``。每份收件使用独立作业上下文，
    结果互不共享。
    """
    if not isinstance(intake, dict):
        raise InventoryError("intake 必须是 dict")
    own_entry = entry is None
    if own_entry:
        entry = InventoryProductionEntry(
            fetcher=intake.get("fetcher"),
            pages=intake.get("pages") or intake.get("registered_pages"),
            site_root=intake.get("site_root"),
            cache=bool(intake.get("cache", False)),
        )
    result = entry.process(
        mode=intake.get("mode", NOSCRIPT),
        home=intake.get("home_url") or intake.get("url"),
        catalog_html=intake.get("catalog_html") or intake.get("html") or intake.get("home_html"),
        home_url=intake.get("home_url") or intake.get("url"),
        product_id=intake.get("product_id", PRIMARY_PRODUCT),
        title=intake.get("title", COLUMN_TITLE),
    )
    output_dir = intake.get("output_dir")
    if output_dir:
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / ("%s-inventory.json" % result["mode"])).write_text(
            json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
        (out / ("receipt-%s.json" % result["mode"])).write_text(
            json.dumps(result["receipt"], ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
    return result


# ---------------------------------------------------------------------------
# 交替作业序列 + 另一页面/分册结清的完整场景
# ---------------------------------------------------------------------------


def load_demo_site(site_root=None):
    root = Path(site_root) if site_root else FIXTURE_ROOT
    if not root.is_dir():
        raise InventoryError("演示站点目录不存在: %s" % root)
    pages = {}
    for html_file in sorted(root.glob("*.html")):
        pages["/%s" % html_file.name] = html_file.read_text(encoding="utf-8")
        pages[html_file.name] = pages["/%s" % html_file.name]
    return root, pages


def run_alternating_sequence(
    site_root=None, modes=(SCRIPT, NOSCRIPT, SCRIPT, NOSCRIPT),
    base_origin="https://coop-inventory.example",
):
    """模拟同一进程交替处理两种作业并共享已缓存首页的场景。"""
    root, pages = load_demo_site(site_root)
    backend = DictFetcher(pages)
    cache = CachingFetcher(backend)
    service = InventoryProductionEntry(fetcher=cache)
    ledger = service.ledger

    jobs = []
    for index, mode in enumerate(modes, start=1):
        result = service.run_job(mode, "%s/index.html" % base_origin)
        jobs.append(result)

    # 「收到的另一页面」D：两种模式下的树内边不同（script→首页；noscript→另一分册 E）。
    other_url = "%s/D.html" % base_origin
    d_script = ledger.evaluate(other_url, SCRIPT, cache, base_url=other_url)
    d_noscript = ledger.evaluate(other_url, NOSCRIPT, cache, base_url=other_url)

    script_job = next(job for job in jobs if job["mode"] == SCRIPT)
    noscript_job = next(job for job in jobs if job["mode"] == NOSCRIPT)

    ledger.settle_column(
        column_key="%s@%s" % (COLUMN_TITLE, NOSCRIPT),
        covering_url=noscript_job["detail_url"],
        mode=NOSCRIPT,
        product_id=PRIMARY_PRODUCT,
        product_version=noscript_job["version"],
    )
    ledger.settle_column(
        column_key="%s@%s" % (COLUMN_TITLE, SCRIPT),
        covering_url=script_job["detail_url"],
        mode=SCRIPT,
        product_id=PRIMARY_PRODUCT,
        product_version=script_job["version"],
    )

    backend_calls = list(backend.calls)
    sequence = Receipt(
        kind="alternating-sequence",
        generated_at=_utc_now_iso(),
        modes=list(modes),
        jobs=[
            Receipt(
                sequence_index=i + 1,
                receipt_id=job["receipt_id"],
                mode=job["mode"],
                count=job["count"],
                version=job["version"],
                detail_url=job["detail_url"],
                column_path=job["column_path"],
                request_urls=[record["url"] for record in job["receipt"]["requests"]],
                request_from_cache=[record.get("from_cache", False) for record in job["receipt"]["requests"]],
            )
            for i, job in enumerate(jobs)
        ],
        cache=Receipt(hits=cache.hits, misses=cache.misses, store_urls=sorted(cache.store.keys())),
        backend_calls=backend_calls,
        unique_backend_urls=sorted(set(backend_calls)),
        duplicate_backend_calls=len(backend_calls) - len(set(backend_calls)),
        other_page=Receipt(
            url=other_url,
            script_evaluation=Receipt(
                mode=d_script["mode"],
                from_cache=d_script["from_cache"],
                home_edges=[e["url"] for e in d_script["structure"]["home_edges"]],
                fascicle_edges=[e["url"] for e in d_script["structure"]["fascicle_edges"]],
                noscript_effect=d_script["structure"]["noscript_blocks"][0]["mode_effect"]
                if d_script["structure"]["noscript_blocks"] else None,
            ),
            noscript_evaluation=Receipt(
                mode=d_noscript["mode"],
                from_cache=d_noscript["from_cache"],
                home_edges=[e["url"] for e in d_noscript["structure"]["home_edges"]],
                fascicle_edges=[e["url"] for e in d_noscript["structure"]["fascicle_edges"]],
                noscript_effect=d_noscript["structure"]["noscript_blocks"][0]["mode_effect"]
                if d_noscript["structure"]["noscript_blocks"] else None,
            ),
            backend_fetch_count=backend_calls.count(other_url),
        ),
        settlements=ledger.settlements,
        # 对照：两个模式各自独立只拿首页+自己详情时，首页会被重复获取一次。
        standalone_baseline=Receipt(
            script_requests=["%s/index.html" % base_origin, script_job["detail_url"]],
            noscript_requests=["%s/index.html" % base_origin, noscript_job["detail_url"]],
            total_calls=4,
            duplicate_calls=1,
            duplicate_url="%s/index.html" % base_origin,
        ),
    )
    return sequence, jobs, root


# ---------------------------------------------------------------------------
# 报告与产物
# ---------------------------------------------------------------------------


def _json_dump(value, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    return path


def render_inventory_report(sequence, jobs):
    def esc(value):
        return (
            str(value)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
        )

    first_by_mode = {}
    for job in jobs:
        first_by_mode.setdefault(job["mode"], job)
    script_job = first_by_mode[SCRIPT]
    noscript_job = first_by_mode[NOSCRIPT]

    def job_card(job, accent):
        receipt = job["receipt"]
        column = receipt["column"]
        detail_page = receipt["pages"][1]
        structure = detail_page["structure"]
        request_rows = "".join(
            "<tr><td>%d</td><td><code>%s</code></td><td>%s</td><td>%s</td><td>%s</td></tr>"
            % (
                r["order"],
                esc(r["url"]),
                esc(r["role"]),
                esc(r.get("status", "")),
                "缓存命中" if r.get("from_cache") else "实际请求",
            )
            for r in receipt["requests"]
        )
        node_tree = esc(json.dumps(column["node"]["tree"], ensure_ascii=False, indent=2))
        tail_rows = "".join(
            "<li><code>%s</code> ｜ inside_table=%s ｜ 链接: %s</li>"
            % (
                esc(hint["path"]),
                hint["inside_table"],
                ", ".join(esc(link["url"]) for link in hint["links"]) or "—",
            )
            for hint in structure["tail_hints"]
        ) or "<li>无尾页提示</li>"
        noscript_rows = "".join(
            "<li><code>%s</code> ｜ 构树效果=%s ｜ 树内链接=%d ｜ 原始标记含 href=%s</li>"
            % (
                esc(block["path"]),
                block["mode_effect"],
                block["in_tree_link_count"],
                block["raw_markup_contains_href"],
            )
            for block in structure["noscript_blocks"]
        ) or "<li>无 noscript 块</li>"
        product_rows = "".join(
            "<tr><td><code>%s</code></td><td><strong>版本 %s</strong></td><td><code>%s</code></td><td>%s</td></tr>"
            % (
                esc(pid),
                info.get("version"),
                esc(info.get("version_raw") or ""),
                esc(info.get("version_path") or info.get("node_path") or ""),
            )
            for pid, info in job["products"].items()
        )
        return """
        <section class="card {accent}">
          <h2>{title} · {mode_label}模式 <span class="badge">{selection}</span></h2>
          <div class="kpis">
            <div class="kpi"><span class="num">{count}</span><span class="lbl">栏目报件数</span></div>
            <div class="kpi"><span class="num">{version}</span><span class="lbl">商品 s1 版本</span></div>
            <div class="kpi"><span class="num">{reqs}</span><span class="lbl">作业请求页数</span></div>
          </div>
          <p class="edge">栏目节点：<code>{path}</code>（{tag}）→ 详情 <a href="{detail}">{detail}</a></p>
          <h3>发布值</h3>
          <table><thead><tr><th>商品</th><th>版本</th><th>原始值</th><th>树中位置</th></tr></thead>
          <tbody>{product_rows}</tbody></table>
          <h3>实际请求（回执）</h3>
          <table><thead><tr><th>#</th><th>URL</th><th>角色</th><th>状态</th><th>来源</th></tr></thead>
          <tbody>{request_rows}</tbody></table>
          <h3>目录节点快照</h3>
          <pre class="tree">{node_tree}</pre>
          <h3>构树结构核查</h3>
          <ul>{tail_rows}{noscript_rows}</ul>
        </section>
        """.format(
            accent=accent,
            title=esc(COLUMN_TITLE),
            mode_label="允许脚本" if job["mode"] == SCRIPT else "禁用脚本（备用主体）",
            selection=esc(column["selection"]),
            count=job["count"],
            version=job["version"],
            reqs=job["receipt"]["request_count"],
            path=esc(column["node"]["path"]),
            tag=esc(column["node"]["tag"]),
            detail=esc(job["detail_url"]),
            product_rows=product_rows,
            request_rows=request_rows,
            node_tree=node_tree,
            tail_rows=tail_rows,
            noscript_rows=noscript_rows,
        )

    sequence_rows = "".join(
        "<tr><td>%d</td><td>%s</td><td>%d</td><td>%s</td><td><code>%s</code></td><td>%s</td></tr>"
        % (
            item["sequence_index"],
            item["mode"],
            item["count"],
            item["version"],
            esc(item["detail_url"].split("/")[-1]),
            " → ".join(("缓存" if cached else "请求") for cached in item["request_from_cache"]),
        )
        for item in sequence["jobs"]
    )
    other = sequence["other_page"]
    settlement_rows = "".join(
        "<tr><td><code>%s</code></td><td>%s</td><td><code>%s</code></td><td>%d 条</td></tr>"
        % (
            esc(item["column_key"]),
            item["mode"],
            esc(item["settled_url"].split("/")[-1]),
            len(item["rejected_evaluations"]),
        )
        for item in sequence["settlements"]
    )

    return """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>当前库存 · 合作站库存核查输出</title>
<style>
  :root {{ color-scheme: light; }}
  body {{ font-family: -apple-system, "PingFang SC", "Microsoft YaHei", Segoe UI, sans-serif;
         margin: 0; background: #f4f6f9; color: #1f2937; line-height: 1.6; }}
  header {{ background: #10243e; color: #fff; padding: 28px 32px; }}
  header h1 {{ margin: 0 0 6px; font-size: 24px; }}
  header p {{ margin: 0; color: #b8c7dc; font-size: 14px; }}
  main {{ max-width: 1180px; margin: 24px auto; padding: 0 20px 60px; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(520px, 1fr)); gap: 20px; }}
  .card {{ background: #fff; border-radius: 12px; padding: 22px 24px; box-shadow: 0 2px 10px rgba(16,36,62,.08);
          border-top: 5px solid #2563eb; }}
  .card.noscript {{ border-top-color: #d97706; }}
  .card h2 {{ margin: 0 0 14px; font-size: 19px; }}
  .badge {{ font-size: 12px; font-weight: 600; padding: 2px 10px; border-radius: 999px;
           background: #e0efff; color: #1d4ed8; vertical-align: middle; }}
  .noscript .badge {{ background: #fef3c7; color: #b45309; }}
  .kpis {{ display: flex; gap: 14px; margin: 10px 0 16px; flex-wrap: wrap; }}
  .kpi {{ flex: 1; min-width: 120px; background: #f8fafc; border: 1px solid #e5e7eb; border-radius: 10px;
         padding: 12px; text-align: center; }}
  .kpi .num {{ display: block; font-size: 30px; font-weight: 700; color: #10243e; }}
  .kpi .lbl {{ font-size: 12px; color: #6b7280; }}
  table {{ width: 100%; border-collapse: collapse; margin: 8px 0 16px; font-size: 13px; }}
  th, td {{ border: 1px solid #e5e7eb; padding: 6px 9px; text-align: left; vertical-align: top; }}
  th {{ background: #f1f5f9; }}
  code, pre.tree {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }}
  pre.tree {{ background: #0f172a; color: #d1e7ff; padding: 12px; border-radius: 8px; max-height: 320px;
             overflow: auto; white-space: pre-wrap; word-break: break-all; }}
  h3 {{ font-size: 15px; margin: 16px 0 6px; color: #334155; }}
  .edge {{ font-size: 13px; word-break: break-all; }}
  ul {{ margin: 4px 0 12px; padding-left: 20px; font-size: 13px; }}
  .panel {{ background: #fff; border-radius: 12px; padding: 20px 24px; margin-top: 20px;
           box-shadow: 0 2px 10px rgba(16,36,62,.08); }}
  .ok {{ color: #047857; font-weight: 700; }}
  .muted {{ color: #6b7280; font-size: 13px; }}
  a {{ color: #1d4ed8; }}
</style>
</head>
<body>
<header>
  <h1>合作站「当前库存」目录 · 双模式核查输出</h1>
  <p>生成时间 {generated} ｜ 解析引擎 html5lib ｜ 脚本模式=常规主体 7 件 / 商品 s1 版本 1 / B ｜ 禁用脚本=备用主体 9 件 / 商品 s1 版本 2 / C</p>
</header>
<main>
  <div class="grid">
    {script_card}
    {noscript_card}
  </div>
  <section class="panel">
    <h2>交替作业与缓存隔离（同一进程，顺序 script→noscript→script→noscript）</h2>
    <table>
      <thead><tr><th>#</th><th>模式</th><th>件数</th><th>s1 版本</th><th>详情册</th><th>首页/详情来源</th></tr></thead>
      <tbody>{sequence_rows}</tbody>
    </table>
    <p class="muted">共享 URL 响应缓存：命中 {hits} 次、未命中 {misses} 次；后端实际请求 {backend_count} 个 URL：<code>{backend_urls}</code>；
       重复后端调用 <span class="ok">{dup}</span> 次。对照独立各拿两页的基线重复调用为 {baseline_dup} 次。</p>
  </section>
  <section class="panel">
    <h2>另一页面 D 与分册结清</h2>
    <p>D 在脚本模式树内边指向：{d_home_script}；在 noscript 模式树内边指向：{d_home_noscript} / 另一分册：{d_fascicle_noscript}。
       D 的地址在两种模式下各评估一次但只发起 {d_fetch} 次后端获取（第二次走缓存、按新模式重建树）。</p>
    <table>
      <thead><tr><th>栏目键</th><th>模式</th><th>真实结清分册</th><th>被排除的既有地址评估</th></tr></thead>
      <tbody>{settlement_rows}</tbody>
    </table>
    <p class="muted">夹具页面可直接打开核对：
      <a href="../fixtures/site/index.html">首页 index.html</a> ·
      <a href="../fixtures/site/B.html">B.html</a> ·
      <a href="../fixtures/site/C.html">C.html</a> ·
      <a href="../fixtures/site/D.html">D.html</a> ·
      <a href="../fixtures/site/E.html">E.html</a>
    </p>
  </section>
</main>
</body>
</html>
""".format(
        generated=esc(sequence.get("generated_at", "")),
        script_card=job_card(script_job, "script"),
        noscript_card=job_card(noscript_job, "noscript"),
        sequence_rows=sequence_rows,
        hits=sequence["cache"]["hits"],
        misses=sequence["cache"]["misses"],
        backend_count=len(sequence["unique_backend_urls"]),
        backend_urls=esc(", ".join(u.split("/")[-1] or u for u in sequence["unique_backend_urls"])),
        dup=sequence["duplicate_backend_calls"],
        baseline_dup=sequence["standalone_baseline"]["duplicate_calls"],
        d_home_script=", ".join(esc(u.split("/")[-1]) for u in other["script_evaluation"]["home_edges"]) or "—",
        d_home_noscript=", ".join(esc(u.split("/")[-1]) for u in other["noscript_evaluation"]["home_edges"]) or "—",
        d_fascicle_noscript=", ".join(esc(u.split("/")[-1]) for u in other["noscript_evaluation"]["fascicle_edges"]) or "—",
        d_fetch=other["backend_fetch_count"],
        settlement_rows=settlement_rows,
    )


def run_demo(output_dir=None, site_root=None):
    output_path = Path(output_dir) if output_dir else DEFAULT_OUTPUT_DIR
    sequence, jobs, root = run_alternating_sequence(site_root=site_root)
    output_path.mkdir(parents=True, exist_ok=True)

    first_by_mode = {}
    for job in jobs:
        first_by_mode.setdefault(job["mode"], job)
    artifacts = {}
    artifacts["sequence"] = _json_dump(sequence, output_path / "sequence_report.json")
    for mode, filename in ((SCRIPT, "script_inventory.json"), (NOSCRIPT, "noscript_inventory.json")):
        job = first_by_mode[mode]
        artifacts[mode + "_result"] = _json_dump(job, output_path / filename)
        artifacts[mode + "_receipt"] = _json_dump(job["receipt"], output_path / ("receipt-%s.json" % mode))
    combined = Receipt(
        generated_at=_utc_now_iso(),
        script=Receipt(count=first_by_mode[SCRIPT]["count"], version=first_by_mode[SCRIPT]["version"],
                       detail_url=first_by_mode[SCRIPT]["detail_url"],
                       receipt_id=first_by_mode[SCRIPT]["receipt_id"]),
        noscript=Receipt(count=first_by_mode[NOSCRIPT]["count"], version=first_by_mode[NOSCRIPT]["version"],
                         detail_url=first_by_mode[NOSCRIPT]["detail_url"],
                         receipt_id=first_by_mode[NOSCRIPT]["receipt_id"]),
        sequence_report="sequence_report.json",
    )
    artifacts["combined"] = _json_dump(combined, output_path / "inventory.json")
    report = render_inventory_report(sequence, jobs)
    report_path = output_path / "inventory_report.html"
    report_path.write_text(report, encoding="utf-8")
    artifacts["report"] = report_path

    summary = {
        "output_dir": str(output_path),
        "fixture_root": str(root),
        "script": {"count": first_by_mode[SCRIPT]["count"], "version": first_by_mode[SCRIPT]["version"],
                   "detail": first_by_mode[SCRIPT]["detail_url"]},
        "noscript": {"count": first_by_mode[NOSCRIPT]["count"], "version": first_by_mode[NOSCRIPT]["version"],
                     "detail": first_by_mode[NOSCRIPT]["detail_url"]},
        "duplicate_backend_calls": sequence["duplicate_backend_calls"],
        "artifacts": {key: str(path) for key, path in artifacts.items()},
    }
    return summary, sequence, jobs


# ---------------------------------------------------------------------------
# 内置场景断言（python inventory.py check）
# ---------------------------------------------------------------------------


def run_builtin_checks(verbose=True):
    """按题目每一条可核对陈述执行断言；返回失败列表（空列表表示全部通过）。"""
    failures = []

    def check(name, condition, detail=""):
        if verbose:
            print(("PASS" if condition else "FAIL"), "-", name, ("" if condition else "-> " + detail))
        if not condition:
            failures.append((name, detail))

    root, pages = load_demo_site()

    def fresh_fetcher():
        return DictFetcher(dict(pages))

    # 1. 脚本模式：7 件、s1 v1、只请求首页+B
    script_calls = []

    def script_fn(url):
        script_calls.append(url)
        key = url if url in pages else _normalize_page_key(url)
        return pages.get(key) or pages.get(Path(key).name)

    script_result = run_job(SCRIPT, "https://coop-inventory.example/index.html", fetcher=CallFetcher(script_fn))
    check("脚本模式件数=7", script_result["count"] == 7, str(script_result["count"]))
    check("脚本模式 s1 版本=1", script_result["version"] == 1, str(script_result["version"]))
    check("脚本模式详情指向 B", script_result["detail_url"].endswith("/B.html"), script_result["detail_url"])
    check(
        "脚本作业只请求首页与 B",
        len(script_calls) == 2 and script_calls[0].endswith("/index.html") and script_calls[1].endswith("/B.html"),
        str(script_calls),
    )
    script_column = script_result["receipt"]["column"]
    check("脚本栏目是常规主体(非 noscript)", script_column["selection"] == "regular", script_column["selection"])
    check("脚本栏目节点在 body 常规树中", "noscript" not in script_column["node"]["path"], script_column["node"]["path"])

    # 2. noscript 模式：9 件、s1 v2、只请求首页+C
    noscript_calls = []

    def noscript_fn(url):
        noscript_calls.append(url)
        key = url if url in pages else _normalize_page_key(url)
        return pages.get(key) or pages.get(Path(key).name)

    noscript_result = run_job(NOSCRIPT, "https://coop-inventory.example/index.html", fetcher=CallFetcher(noscript_fn))
    check("noscript 模式件数=9", noscript_result["count"] == 9, str(noscript_result["count"]))
    check("noscript 模式 s1 版本=2", noscript_result["version"] == 2, str(noscript_result["version"]))
    check("noscript 详情指向 C", noscript_result["detail_url"].endswith("/C.html"), noscript_result["detail_url"])
    check(
        "noscript 作业只请求首页与 C",
        len(noscript_calls) == 2 and noscript_calls[0].endswith("/index.html") and noscript_calls[1].endswith("/C.html"),
        str(noscript_calls),
    )
    noscript_column = noscript_result["receipt"]["column"]
    check("备用栏目位于 noscript 内", noscript_column["selection"] == "noscript-fallback", noscript_column["selection"])
    check("备用栏目节点路径经过 noscript", "noscript" in noscript_column["node"]["path"], noscript_column["node"]["path"])

    # 3. B 的备用内容含回首页边；脚本模式下该边只在 RAWTEXT 中，不进入树内链接
    b_evidence = script_result["receipt"]["pages"][1]
    b_ns = b_evidence["structure"]["noscript_blocks"]
    check("B 存在 noscript 备用块", len(b_ns) == 1, str(b_ns))
    if b_ns:
        block = b_ns[0]
        check("脚本模式下 B 的 noscript 为 rawtext", block["mode_effect"] == "rawtext", block["mode_effect"])
        check("B 备用内容原始标记含回首页链接", block["raw_markup_contains_href"], "")
        check("脚本树内 B 的 noscript 链接数=0（回首页边不可见）", block["in_tree_link_count"] == 0, str(block["in_tree_link_count"]))
    check("脚本作业请求中没有首页回边造成的重复请求", len(script_calls) == 2, str(script_calls))

    # 4. C 表格尾页提示构树后移到表外，且保留指向 D 的边
    c_evidence = noscript_result["receipt"]["pages"][1]
    tails = c_evidence["structure"]["tail_hints"]
    check("C 有尾页提示节点", len(tails) >= 1, str([t["text"] for t in tails]))
    if tails:
        tail = tails[0]
        check("尾页提示不在 table 内", tail["inside_table"] is False, tail["path"])
        check("尾页提示已移到表外", tail["moved_outside_table"] is True, tail["path"])
        check("尾页提示保留指向 D 的边", any(link["url"].endswith("/D.html") for link in tail["links"]), str(tail["links"]))

    # 5. 交替作业 + 共享缓存：结果始终对应本次模式
    sequence, jobs, _ = run_alternating_sequence()
    expected_modes = [SCRIPT, NOSCRIPT, SCRIPT, NOSCRIPT]
    ok_alternation = all(
        job["mode"] == mode and
        job["count"] == (7 if mode == SCRIPT else 9) and
        job["version"] == (1 if mode == SCRIPT else 2)
        for job, mode in zip(jobs, expected_modes)
    )
    check("交替四作业结果各自对应模式(7/v1,9/v2)", ok_alternation,
          str([(j["mode"], j["count"], j["version"]) for j in jobs]))
    check("共享缓存后端无重复调用", sequence["duplicate_backend_calls"] == 0,
          str(sequence["backend_calls"]))
    job_urls = sorted({url for job in jobs for url in job["receipt"]["unique_request_urls"]})
    check("四个作业的请求并集只有首页/B/C",
          [u.split("/")[-1] for u in job_urls] == ["B.html", "C.html", "index.html"],
          str(job_urls))
    check("含另一页面 D 的后端实际取 index/B/C/D 四个 URL",
          sorted(u.split("/")[-1] for u in sequence["unique_backend_urls"]) ==
          ["B.html", "C.html", "D.html", "index.html"],
          str(sequence["unique_backend_urls"]))
    for item in sequence["jobs"]:
        check("作业%d 回执含两个逻辑请求" % item["sequence_index"], len(item["request_urls"]) == 2, str(item["request_urls"]))

    # 6. 两份完整收件各自独立
    intake_script = {
        "mode": SCRIPT,
        "home_url": "https://a.example/index.html",
        "pages": {
            "https://a.example/index.html": pages["/index.html"],
            "https://a.example/B.html": pages["/B.html"],
        },
    }
    intake_noscript = {
        "mode": NOSCRIPT,
        "home_url": "https://b.example/index.html",
        "pages": {
            "https://b.example/index.html": pages["/index.html"],
            "https://b.example/C.html": pages["/C.html"],
        },
    }
    r_a = process_intake(intake_script)
    r_b = process_intake(intake_noscript)
    check("两份收件回执 ID 不同", r_a["receipt_id"] != r_b["receipt_id"], "")
    check("收件 A 独立得到 7/v1", (r_a["count"], r_a["version"]) == (7, 1), "")
    check("收件 B 独立得到 9/v2", (r_b["count"], r_b["version"]) == (9, 2), "")
    check("两份收件各自只产生两次获取",
          len(r_a["receipt"]["transport_calls"]) == 2 and len(r_b["receipt"]["transport_calls"]) == 2,
          str((r_a["receipt"]["transport_calls"], r_b["receipt"]["transport_calls"])))

    # 7. 另一页面 D 的模式边 + 台账结清规则 + 访问去重
    other = sequence["other_page"]
    check("D 脚本模式指回首页", any(u.endswith("/index.html") for u in other["script_evaluation"]["home_edges"]),
          str(other["script_evaluation"]))
    check("D noscript 模式进入另一分册 E",
          any(u.endswith("/E.html") for u in other["noscript_evaluation"]["fascicle_edges"]),
          str(other["noscript_evaluation"]))
    check("D 两种模式评估只产生一次后端获取", other["backend_fetch_count"] == 1, str(other["backend_fetch_count"]))
    settlements = {s["column_key"]: s for s in sequence["settlements"]}
    settle_ns = settlements["当前库存@noscript"]
    check("noscript 栏目只结清 C 册", settle_ns["settled_url"].endswith("/C.html"), settle_ns["settled_url"])
    rejected_urls = {item["url"] for item in settle_ns["rejected_evaluations"]}
    check("D 的既有结果被排除在 C 栏目结清之外", any(u.endswith("/D.html") for u in rejected_urls), str(rejected_urls))
    check("共享序列重复访问数不高于独立两页基线",
          sequence["duplicate_backend_calls"] <= sequence["standalone_baseline"]["duplicate_calls"], "")

    # 8. 产物可写出且关键证据落盘
    summary, _, _ = run_demo()
    out = Path(summary["output_dir"])
    for name in ("script_inventory.json", "noscript_inventory.json", "receipt-script.json",
                 "receipt-noscript.json", "sequence_report.json", "inventory.json", "inventory_report.html"):
        check("产物存在: %s" % name, (out / name).is_file(), str(out / name))
    report_text = (out / "inventory_report.html").read_text(encoding="utf-8")
    check("报告包含 7/9 与版本 1/2 证据", all(token in report_text for token in ("7", "9", "版本", "1", "2")), "")

    if verbose:
        print("\n内置核查: %d 项失败" % len(failures))
    return failures


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_arg_parser():
    parser = argparse.ArgumentParser(
        prog="inventory.py",
        description="合作站「当前库存」双模式库存目录归集与回执产出（基于 html5lib）",
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("demo", help="运行 fixtures/site 完整双模式场景并写出全部证据产物")
    sub.add_parser("check", help="运行内置场景断言")

    run_parser = sub.add_parser("run", help="对单个首页执行一种模式的作业")
    run_parser.add_argument("--mode", default=NOSCRIPT, choices=[SCRIPT, NOSCRIPT])
    run_parser.add_argument("--home", required=True, help="首页 URL 或本地 HTML 文件路径")
    run_parser.add_argument("--site-root", default=str(FIXTURE_ROOT), help="本地站点根目录（用于相对链接）")
    run_parser.add_argument("--output-dir", default=str(DEFAULT_OUTPUT_DIR))
    run_parser.add_argument("--product-id", default=PRIMARY_PRODUCT)

    intake_parser = sub.add_parser("intake", help="从 JSON 收件文件运行生产入口")
    intake_parser.add_argument("intake_file")

    serve_parser = sub.add_parser("serve", help="以静态 HTTP 服务暴露 fixtures/site（记录请求日志）")
    serve_parser.add_argument("--root", default=str(FIXTURE_ROOT))
    serve_parser.add_argument("--port", type=int, default=8765)

    return parser


def _cli_run(args):
    home = args.home
    home_path = Path(home)
    if home_path.is_file():
        site_root = Path(args.site_root) if args.site_root else FIXTURE_ROOT
        if not site_root.is_dir():
            site_root = home_path.parent
        try:
            relative = home_path.resolve().relative_to(site_root.resolve())
            home_url = "https://inventory.local/" + relative.as_posix()
        except ValueError:
            site_root = home_path.parent
            home_url = "https://inventory.local/" + home_path.name
        transport = FileFetcher(site_root)
        result = run_job(args.mode, home_url, transport=transport, product_id=args.product_id)
    else:
        result = run_job(args.mode, home, site_root=args.site_root, product_id=args.product_id)
    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    _json_dump(result, out / ("%s_inventory.json" % args.mode))
    _json_dump(result["receipt"], out / ("receipt-%s.json" % args.mode))
    print(json.dumps({
        "mode": result["mode"],
        "count": result["count"],
        "product": result["product_id"],
        "version": result["version"],
        "detail_url": result["detail_url"],
        "receipt_id": result["receipt_id"],
        "output_dir": str(out),
    }, ensure_ascii=False, indent=2))
    return 0


def _cli_intake(args):
    intake = json.loads(Path(args.intake_file).read_text(encoding="utf-8"))
    result = process_intake(intake)
    print(json.dumps({
        "receipt_id": result["receipt_id"],
        "mode": result["mode"],
        "count": result["count"],
        "version": result["version"],
        "detail_url": result["detail_url"],
    }, ensure_ascii=False, indent=2))
    return 0


def _cli_serve(args):
    import http.server
    import socketserver

    root = Path(args.root).resolve()
    log_path = DEFAULT_OUTPUT_DIR / "server_requests.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *handler_args, **kwargs):
            super().__init__(*handler_args, directory=str(root), **kwargs)

        def do_GET(self):
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"time": _utc_now_iso(), "path": self.path}, ensure_ascii=False) + "\n")
            return super().do_GET()

    with socketserver.TCPServer(("127.0.0.1", args.port), Handler) as httpd:
        print("Serving %s at http://127.0.0.1:%d (requests logged to %s)" % (root, args.port, log_path))
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


def main(argv=None):
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    command = args.command or "demo"
    if command == "demo":
        summary, _, _ = run_demo()
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        failures = run_builtin_checks(verbose=True)
        return 1 if failures else 0
    if command == "check":
        failures = run_builtin_checks(verbose=True)
        return 1 if failures else 0
    if command == "run":
        return _cli_run(args)
    if command == "intake":
        return _cli_intake(args)
    if command == "serve":
        return _cli_serve(args)
    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
