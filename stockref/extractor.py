"""HTML extraction for repository cards and stock descriptions.

The repository pages and incremental fragments are HTML documents or
fragments parsed with the html5lib tree builder shipped in this workspace.
Cards are elements carrying ``data-card-id`` (or the ``card`` class); formal
descriptions are elements carrying ``data-note-id`` (or the ``stock-note``
class).  Both roles may carry ``data-stock-ref``: a card references a
description identifier, and a description may reference another description.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

import html5lib

CARD_ID_ATTR = "data-card-id"
CARD_ATTR = "data-card"
NOTE_ID_ATTR = "data-note-id"
NOTE_ATTR = "data-note"
CANDIDATE_ID_ATTR = "data-candidate-id"
REF_ATTR = "data-stock-ref"
STATUS_ATTR = "data-status"
FORMAL_ATTR = "data-formal"
STOCK_ATTR = "data-stock"
STOCK_QTY_ATTRS = ("data-stock", "data-qty", "data-count", "data-quantity", "data-amount")
STOCK_CLASS_HINTS = ("stock", "qty", "quantity", "count", "inventory")

XHTML_NAMESPACE = "http://www.w3.org/1999/xhtml"

_CARD_CLASS_TOKENS = {"card"}
_NOTE_CLASS_TOKENS = {"stock-note", "note", "description"}
_WITHDRAWN_STATUS = {"withdrawn", "retracted", "revoked", "retract", "撤回", "已撤回", "撤销"}
_OFFICIAL_STATUS = {"official", "formal", "active", "published", "effective", "正式", "有效"}
_DRAFT_STATUS = {"draft", "pending", "unpublished", "草稿", "待发布"}
_WITHDRAWN_CLASSES = {"withdrawn", "retracted", "revoked", "withdrew"}
_OFFICIAL_CLASSES = {"official", "formal", "published"}

_TAG_RE = re.compile(
    r"<!--.*?-->|<!\[CDATA\[.*?\]\]>|<!DOCTYPE[^>]*>|</?[a-zA-Z][^>]*>",
    re.DOTALL | re.IGNORECASE,
)
_STOCK_NUMBER_RE = re.compile(r"([0-9][0-9,]*)")
_STOCK_LABEL_RE = re.compile(r"(?:库存|库存量|stock)\s*[:：=]?\s*([0-9][0-9,]*)", re.IGNORECASE)


def local_name(tag: Any) -> str:
    """Return the local tag name, stripping an XML/XHTML namespace."""
    if not isinstance(tag, str):
        return ""
    if tag.startswith("{"):
        return tag.split("}", 1)[1]
    return tag


def element_text(element: Any) -> str:
    """Concatenate all text inside an ElementTree element and normalize whitespace."""
    chunks: List[str] = []

    def walk(node: Any) -> None:
        if node.text:
            chunks.append(node.text)
        for child in list(node):
            walk(child)
            if child.tail:
                chunks.append(child.tail)

    walk(element)
    return normalize_text("".join(chunks))


def normalize_text(value: Optional[str]) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", value).strip()


def parse_html(markup: str, kind: str) -> Any:
    """Parse a whole page (``kind='page'``) or an incremental fragment."""
    if kind == "fragment":
        return html5lib.parseFragment(markup, treebuilder="etree")
    return html5lib.parse(markup, treebuilder="etree")


def build_parent_map(root: Any) -> Dict[Any, Any]:
    parent_map: Dict[Any, Any] = {}
    for parent in root.iter():
        for child in list(parent):
            parent_map[child] = parent
    return parent_map


def dom_path(element: Any, parent_map: Dict[Any, Any]) -> str:
    parts: List[str] = []
    current = element
    while current is not None:
        name = local_name(getattr(current, "tag", ""))
        if name in ("DOCUMENT_FRAGMENT", ""):
            current = parent_map.get(current)
            continue
        identifier = (
            current.get(CARD_ID_ATTR) or
            current.get(NOTE_ID_ATTR) or
            current.get("id")
        )
        if identifier:
            parts.append(f"{name}[{identifier}]")
        else:
            parent = parent_map.get(current)
            if parent is not None:
                same_name = [
                    child for child in list(parent) if local_name(getattr(child, "tag", "")) == name
                ]
                try:
                    position = same_name.index(current) + 1
                except ValueError:
                    position = 1
                parts.append(f"{name}[{position}]")
            else:
                parts.append(name)
        current = parent_map.get(current)
    return "/" + "/".join(reversed(parts)) if parts else ""


def raw_table_spans(markup: str) -> List[Tuple[int, int]]:
    """Return character spans of ``<table>...</table>`` regions in raw markup."""
    spans: List[Tuple[int, int]] = []
    open_stack: List[int] = []
    for match in _TAG_RE.finditer(markup):
        token = match.group(0)
        if token.startswith("<!--") or token.startswith("<!"):
            continue
        if token.startswith("</"):
            name_match = re.match(r"</\s*([a-zA-Z0-9-]+)", token)
            name = name_match.group(1).lower() if name_match else ""
            if name == "table" and open_stack:
                spans.append((open_stack.pop(), match.end()))
        else:
            name_match = re.match(r"<\s*([a-zA-Z0-9-]+)", token)
            name = name_match.group(1).lower() if name_match else ""
            if name == "table" and not token.rstrip().endswith("/>"):
                open_stack.append(match.start())
    end = len(markup)
    while open_stack:
        spans.append((open_stack.pop(), end))
    return spans


def locate_tag_start(markup: str, attr: str, value: str) -> Optional[int]:
    """Locate the start offset of the opening tag carrying ``attr="value"``."""
    escaped_value = re.escape(value)
    alternative = r"\"" + escaped_value + r"\"|'" + escaped_value + r"'|" + escaped_value
    pattern = re.compile(re.escape(attr) + r"\s*=\s*(?:" + alternative + r")")
    match = pattern.search(markup)
    if not match:
        return None
    tag_start = markup.rfind("<", 0, match.start())
    return tag_start if tag_start >= 0 else match.start()


def parse_stock(attributes: Dict[str, str], text: str, element: Any = None) -> Optional[int]:
    for attr_name in STOCK_QTY_ATTRS:
        raw_value = attributes.get(attr_name)
        if raw_value is not None:
            number = _STOCK_NUMBER_RE.search(str(raw_value).replace(",", ""))
            if number:
                return int(number.group(1).replace(",", ""))
    if element is not None:
        for descendant in element.iter():
            if descendant is element:
                continue
            classes = class_tokens(descendant)
            if any(hint in classes for hint in STOCK_CLASS_HINTS):
                descendant_text = normalize_text(element_text(descendant))
                number = _STOCK_NUMBER_RE.search(descendant_text.replace(",", ""))
                if number and len(descendant_text) <= 12:
                    return int(number.group(1).replace(",", ""))
    label_match = _STOCK_LABEL_RE.search(text)
    if label_match:
        return int(label_match.group(1).replace(",", ""))
    return None


def class_tokens(element: Any) -> set:
    raw_class = element.get("class") or ""
    return {token.strip().lower() for token in raw_class.split() if token.strip()}


def normalize_status(attributes: Dict[str, str], classes: set) -> str:
    status = normalize_text(attributes.get(STATUS_ATTR)).lower()
    if status in _WITHDRAWN_STATUS:
        return "withdrawn"
    if status in _OFFICIAL_STATUS:
        return "official"
    if status in _DRAFT_STATUS:
        return "draft"
    if classes & _WITHDRAWN_CLASSES:
        return "withdrawn"
    if attributes.get(FORMAL_ATTR, "").lower() in ("true", "1", "yes", "on"):
        return "official"
    if classes & _OFFICIAL_CLASSES:
        return "official"
    return "official"


def _ref_value(element: Any) -> Optional[str]:
    ref = element.get(REF_ATTR)
    if ref:
        return ref.strip().lstrip("#") or None
    for descendant in element.iter():
        if descendant is element:
            continue
        ref = descendant.get(REF_ATTR)
        if ref:
            return ref.strip().lstrip("#") or None
    return None


def _location(element: Any, markup: str, parent_map: Dict[Any, Any],
              identifier_attr: str, identifier_value: str) -> Dict[str, Any]:
    ancestors = []
    parent = parent_map.get(element)
    while parent is not None:
        ancestors.append(local_name(getattr(parent, "tag", "")))
        parent = parent_map.get(parent)
    tag_offset = locate_tag_start(markup, identifier_attr, identifier_value) if identifier_value else None
    authored_in_table = None
    if tag_offset is not None:
        authored_in_table = any(start <= tag_offset < end for start, end in raw_table_spans(markup))
    dom_in_table = "table" in ancestors
    if authored_in_table and not dom_in_table:
        region = "table-foster-outside"
        region_label = "表内登记，构树后移到表外（来源仍属本仓）"
    elif authored_in_table or dom_in_table:
        region = "table"
        region_label = "表格区域内"
    else:
        region = "page-body"
        region_label = "页面正文区域"
    return {
        "dom_path": dom_path(element, parent_map),
        "dom_parent": ancestors[0] if ancestors else "",
        "dom_in_table": dom_in_table,
        "authored_in_table": authored_in_table,
        "region": region,
        "region_label": region_label,
        "tag_offset": tag_offset,
    }


def _source_provenance(source: Dict[str, Any]) -> Dict[str, Any]:
    kind = source.get("kind", "page")
    label = source.get("label") or source.get("id")
    if kind == "fragment":
        origin_label = f"片段·{label}" if label and label != source.get("id") else f"片段 {source['id']}"
    else:
        origin_label = "整页"
    return {
        "source_kind": kind,
        "source_id": source["id"],
        "source_label": label,
        "origin_label": origin_label,
    }


def extract_source(source: Dict[str, Any], markup: str) -> Dict[str, List[Dict[str, Any]]]:
    """Extract normalized card and description records from one source markup."""
    kind = source.get("kind", "page")
    root = parse_html(markup, kind)
    parent_map = build_parent_map(root)
    provenance = _source_provenance(source)

    cards: List[Dict[str, Any]] = []
    notes: List[Dict[str, Any]] = []
    card_occurrence = 0
    note_occurrence: Dict[str, int] = {}

    for element in root.iter():
        tag_name = local_name(getattr(element, "tag", ""))
        if tag_name in ("html", "head", "body", "DOCUMENT_FRAGMENT", ""):
            continue
        attributes = dict(element.attrib) if hasattr(element, "attrib") else {}
        classes = class_tokens(element)

        has_note_marker = bool(element.get(NOTE_ID_ATTR) or element.get(NOTE_ATTR))
        has_card_marker = bool(
            element.get(CARD_ID_ATTR) or element.get(CARD_ATTR) or element.get("data-card")
        )
        is_note = has_note_marker or bool(classes & _NOTE_CLASS_TOKENS)
        is_card = has_card_marker or bool(classes & _CARD_CLASS_TOKENS)

        if is_note:
            note_id = (
                element.get(NOTE_ID_ATTR) or
                element.get(NOTE_ATTR) or
                element.get("id") or
                f"note-{len(notes) + 1}"
            ).strip()
            occurrence = note_occurrence.get(note_id, 0)
            note_occurrence[note_id] = occurrence + 1
            candidate_id = (
                element.get(CANDIDATE_ID_ATTR) or
                f"{source['id']}::{note_id}#{occurrence + 1}"
            ).strip()
            text = element_text(element)
            record_repo = element.get("data-repo") or element.get("data-owner-repo") or source["repo"]
            location = _location(
                element, markup, parent_map, CANDIDATE_ID_ATTR if element.get(CANDIDATE_ID_ATTR) else NOTE_ID_ATTR,
                element.get(CANDIDATE_ID_ATTR) or note_id,
            )
            notes.append({
                "candidate_id": candidate_id,
                "note_id": note_id,
                "repo": record_repo,
                "repo_source": source["repo"],
                **provenance,
                "status": normalize_status(attributes, classes),
                "formal": normalize_status(attributes, classes) == "official",
                "text": text,
                "stock": parse_stock(attributes, text, element),
                "ref": _ref_value(element),
                "occurrence": occurrence + 1,
                "attributes": attributes,
                "location": location,
            })
        elif is_card:
            card_occurrence += 1
            card_id = (
                element.get(CARD_ID_ATTR) or
                element.get(CARD_ATTR) or
                element.get("id") or
                f"card-{source['id']}-{card_occurrence}"
            ).strip()
            text = element_text(element)
            record_repo = element.get("data-repo") or element.get("data-owner-repo") or source["repo"]
            location = _location(
                element, markup, parent_map, CARD_ID_ATTR if element.get(CARD_ID_ATTR) else "id",
                element.get(CARD_ID_ATTR) or element.get("id") or card_id,
            )
            cards.append({
                "card_id": card_id,
                "repo": record_repo,
                "repo_source": source["repo"],
                **provenance,
                "name": normalize_text(element.get("data-card-name") or element.get("data-name") or element.get("title")) or card_id,
                "card_text": text,
                "ref": _ref_value(element),
                "face_stock": parse_stock(attributes, text, element),
                "release_prepared": element.get("data-release-prepared", "").lower() in ("true", "1", "yes"),
                "occurrence": card_occurrence,
                "attributes": attributes,
                "location": location,
            })

    return {"cards": cards, "notes": notes}


def extract_html(markup: str, repo: str = "jia", kind: str = "page",
                 source_id: Optional[str] = None, label: Optional[str] = None) -> Dict[str, List[Dict[str, Any]]]:
    """Convenience entry point for probes that already have HTML strings."""
    source = {
        "id": source_id or f"inline-{kind}",
        "repo": repo,
        "kind": kind,
        "label": label or source_id or ("整页" if kind == "page" else "片段"),
    }
    return extract_source(source, markup)
