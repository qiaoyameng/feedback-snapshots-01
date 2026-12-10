"""Parse vendor HTML into a span-aware intermediate representation.

The output is deliberately explicit about where every value came from.  A row
value is either written in the row itself, inherited from a vertically or
horizontally merged cell, or genuinely blank.  Merged coverage is clamped to
one table group: an unfinished span in a group never leaks into the next group
or the next page.
"""

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import html5lib

from .normalize import (
    clean_text,
    normalize_key,
    parse_iso,
    parse_offset,
    parse_quantity,
    parse_record_key,
)


FIELD_ALIASES = {
    "region": ("地区", "区域", "大区", "片区", "省区", "销售区", "region", "area", "zone"),
    "model": ("型号", "机型", "产品", "品名", "model", "type", "sku"),
    "record": (
        "记录号", "记录编号", "单号", "单据号", "编号", "序号", "记录",
        "record", "recordid", "recordno", "docno", "id", "no",
    ),
    "qty": (
        "数量", "件数", "数目", "补件数", "改动数", "qty", "quantity",
        "amount", "pieces", "pcs", "件",
    ),
    "status": (
        "状态", "备注", "说明", "处理", "类型", "标记", "撤回标记",
        "status", "note", "remarks", "comment", "kind", "marker",
    ),
    "version": ("版本", "版次", "version", "revision"),
    "target_version": (
        "撤回版本", "退回版本", "目标版本", "原版本", "对应版本", "版本号",
        "targetversion", "withdrawversion", "reversesversion", "versiontarget",
    ),
}

DEFAULT_COLUMNS = {
    "region": 0,
    "model": 1,
    "record": 2,
    "qty": 3,
    "status": 4,
    "version": 5,
    "target_version": 6,
}

WITHDRAW_TOKENS = (
    "正式撤回", "完整退回", "撤回", "退回", "撤销", "作废", "冲销",
    "withdraw", "withdrawn", "reversal", "reversed", "returned", "void",
)

PAGE_KINDS = {
    "supplement": ("supplement", "补页", "补件", "补录", "追加", "附加"),
    "base": ("base", "首页", "首版", "正页", "原始", "主表"),
    "continuation": ("continuation", "续页", "续", "next"),
    "withdrawal": ("withdrawal", "撤回", "退回"),
}


@dataclass
class SourceCell:
    cell_id: str
    text: str
    row: int
    col: int
    rowspan: int = 1
    colspan: int = 1
    requested_rowspan: int = 1
    requested_colspan: int = 1
    clamped: bool = False
    attributes: dict = field(default_factory=dict)

    def to_dict(self):
        return {
            "cell_id": self.cell_id,
            "text": self.text,
            "anchor": {"row": self.row, "col": self.col},
            "rowspan": self.rowspan,
            "colspan": self.colspan,
            "requested_rowspan": self.requested_rowspan,
            "requested_colspan": self.requested_colspan,
            "clamped": self.clamped,
            "source_row": self.row + 1,
            "attributes": dict(self.attributes),
        }


@dataclass
class Slot:
    cell: SourceCell
    explicit: bool
    row_offset: int = 0
    col_offset: int = 0


@dataclass
class Row:
    document_id: str
    page_no: int
    table_index: int
    group_index: int
    row_index: int
    source_row: int
    record_id: str
    region: str
    model: str
    qty: object
    status: str
    fields: dict
    raw: dict
    page_kind: str
    document_kind: str
    received_at: str
    publication_version: str
    version_declared: bool
    signer: str
    signed_at: object
    signature_digest: str
    source_path: str
    source_sha256: str
    is_header: bool = False
    is_repeat_preview: bool = False
    withdrawal: object = None
    row_attributes: dict = field(default_factory=dict)

    def to_dict(self):
        return dict(self.__dict__)


@dataclass
class Grid:
    document_id: str
    page_no: int
    table_index: int
    group_index: int
    group_id: str
    row_count: int
    cells: list
    coverage: list

    def to_dict(self):
        return {
            "document_id": self.document_id,
            "page_no": self.page_no,
            "table_index": self.table_index,
            "group_index": self.group_index,
            "group_id": self.group_id,
            "row_count": self.row_count,
            "cells": [cell.to_dict() for cell in self.cells],
            "coverage": list(self.coverage),
        }


def normalize_time(value):
    stamp = parse_iso(value)
    if stamp is None:
        raise ValueError("not an ISO timestamp: %r" % (value,))
    return stamp.isoformat().replace("+00:00", "Z")


def _class_tokens(element):
    return {token.casefold() for token in clean_text(element.get("class")).split()}


def _meta_map(root):
    result = {}
    for meta in root.iter("meta"):
        key = clean_text(meta.get("name") or meta.get("property")).casefold()
        if key and key not in result:
            result[key] = clean_text(meta.get("content"))
    return result


def _first_meta(meta, keys):
    for key in keys:
        for candidate in (key, key.replace("-", ""), key.replace("-", "_")):
            if candidate in meta and meta[candidate]:
                return meta[candidate]
    return None


def normalize_kind(value):
    text = normalize_key(value).replace("-", "").replace("_", "")
    if not text:
        return ""
    for kind, aliases in PAGE_KINDS.items():
        for alias in aliases:
            candidate = normalize_key(alias).replace("-", "").replace("_", "")
            if candidate and (text == candidate or candidate in text):
                return kind
    return text


def _header_field(label):
    key = normalize_key(label)
    key = re.sub(r"[\s:：()（）\[\]【】/\\|·,，.。_-]+", "", key)
    if not key:
        return None
    for field_name, aliases in FIELD_ALIASES.items():
        for alias in aliases:
            normalized = re.sub(r"[\s:：()（）\[\]【】/\\|·,，.。_-]+", "", normalize_key(alias))
            if key == normalized:
                return field_name
    for field_name, aliases in FIELD_ALIASES.items():
        for alias in aliases:
            normalized = re.sub(r"[\s:：()（）\[\]【】/\\|·,，.。_-]+", "", normalize_key(alias))
            if len(normalized) >= 2 and normalized in key:
                return field_name
    return None


def _cell_text(cell):
    return clean_text("".join(cell.itertext()))


def _parse_positive_int(value, default):
    if value is None:
        return default
    text = clean_text(value)
    if text == "":
        return default
    try:
        parsed = int(float(text))
    except ValueError:
        return default
    return parsed


def _row_span_value(value, remaining):
    if value is None:
        return 1, 1
    text = clean_text(value).casefold()
    if text in ("", "1"):
        return 1, 1
    if text == "0":
        return max(1, remaining), 0
    requested = _parse_positive_int(value, 1)
    return max(1, requested), max(1, requested)


def _span_value(value, default=1):
    return max(1, _parse_positive_int(value, default))


def _direct_rows(group):
    return [child for child in list(group) if child.tag == "tr"]


def _contains(parent, child):
    for node in parent.iter():
        if node is child:
            return True
    return False


def _page_containers(root):
    containers = []

    def visit(element, inherited):
        if inherited is not None and _contains(element, inherited):
            pass
        classes = _class_tokens(element)
        is_page = "page" in classes and "page-break" not in classes and "pagebreak" not in classes
        if is_page:
            if inherited is None:
                if any(True for _ in element.iter("table")):
                    containers.append(element)
            for child in list(element):
                visit(child, inherited if inherited is not None else element)
        else:
            for child in list(element):
                visit(child, inherited)

    visit(root, None)
    return containers


def _table_ancestors(root):
    parent_of = {}
    for parent in root.iter():
        for child in list(parent):
            parent_of[child] = parent
    return parent_of


def _is_in_any_table(element, parents):
    node = parents.get(element)
    while node is not None:
        if node.tag == "table":
            return True
        node = parents.get(node)
    return False


def _extract_page_kind(element, document_kind):
    for key in ("data-page-kind", "data-kind", "kind"):
        value = element.get(key)
        if value:
            return normalize_kind(value)
    return document_kind


def _table_columns(table, groups, base_attrs):
    text_fields = table.get("data-fields")
    mapping = {}
    if text_fields:
        names = [part.strip() for part in re.split(r"[,，;；|]", text_fields) if part.strip()]
        for index, name in enumerate(names):
            field_name = _header_field(name)
            if field_name:
                mapping.setdefault(field_name, index)
    for field_name in FIELD_ALIASES:
        attr = table.get("data-%s-col" % field_name)
        if attr:
            mapping.setdefault(field_name, _parse_positive_int(attr, DEFAULT_COLUMNS[field_name]))
    if mapping:
        return mapping

    header_rows = []
    for group in groups:
        rows = _direct_rows(group)
        for row in rows:
            cells = [child for child in list(row) if child.tag in ("td", "th")]
            if not cells:
                continue
            if any(cell.tag == "th" for cell in cells) or row.get("data-header") in ("1", "true", "yes"):
                header_rows.append((row, cells))
                if all(cell.tag == "th" for cell in cells):
                    continue
                break
            else:
                break
    if not header_rows:
        return dict(DEFAULT_COLUMNS)

    for row, cells in header_rows:
        col = 0
        for cell in cells:
            colspan = _span_value(cell.get("colspan"))
            label = _cell_text(cell) or cell.get("data-field", "")
            field_name = _header_field(label)
            if field_name:
                for offset in range(colspan):
                    mapping.setdefault(field_name, col + offset)
            col += colspan
    if not mapping:
        return dict(DEFAULT_COLUMNS)
    used = set(mapping.values())
    remaining = [name for name in ("region", "model", "record", "qty", "status", "version", "target_version") if name not in mapping]
    for name in remaining:
        for index in range(16):
            if index not in used:
                mapping[name] = index
                used.add(index)
                break
    return mapping


def _cell_attributes(cell):
    attrs = {}
    for key in (
        "data-field", "data-region", "data-model", "data-record", "data-record-id",
        "data-qty", "data-quantity", "data-status", "data-target-version",
        "data-version", "data-value", "data-field-value",
        "data-withdraw", "data-withdraw-marker", "data-target-version",
    ):
        if key in cell.attrib:
            attrs[key] = cell.attrib.get(key)
    return attrs


def _row_attributes(row):
    attrs = {}
    for key in (
        "data-repeat", "data-repeat-of", "data-preview", "data-withdraw",
        "data-target-version", "data-version", "data-page-kind", "data-kind",
        "data-record", "data-record-id", "data-region", "data-model", "data-qty",
        "data-status", "class", "data-withdraw-marker",
    ):
        if key in row.attrib:
            attrs[key] = row.attrib.get(key)
    return attrs


def _cell_explicit_value(cell, cell_attrs):
    for attr in ("data-value", "data-field-value"):
        if attr in cell_attrs and clean_text(cell_attrs[attr]):
            return clean_text(cell_attrs[attr])
    for attr in (
        "data-region", "data-model", "data-record", "data-record-id",
        "data-qty", "data-quantity", "data-status", "data-target-version",
    ):
        if attr in cell_attrs and clean_text(cell_attrs[attr]):
            return clean_text(cell_attrs[attr])
    return cell.text


def _field_trace(field_name, slot, col_map):
    cell = slot.cell
    attrs = dict(cell.attributes)
    value = _cell_explicit_value(cell, attrs)
    inherited = (not slot.explicit) or slot.row_offset > 0 or slot.col_offset > 0
    if field_name == "qty":
        parsed = parse_quantity(value)
        blank = parsed is None
    elif field_name == "record":
        parsed = parse_record_key(value)
        blank = parsed == ""
    else:
        parsed = clean_text(value)
        blank = parsed == ""
    if inherited:
        kind = "inherited"
    elif blank:
        kind = "explicit_blank"
    else:
        kind = "explicit"
    return {
        "field": field_name,
        "kind": kind,
        "value": parsed,
        "raw": value,
        "cell_id": cell.cell_id,
        "anchor": {
            "row": cell.row,
            "col": cell.col,
        },
        "span": {
            "rowspan": cell.rowspan,
            "colspan": cell.colspan,
            "requested_rowspan": cell.requested_rowspan,
            "requested_colspan": cell.requested_colspan,
            "row_offset": slot.row_offset,
            "col_offset": slot.col_offset,
            "clamped": cell.clamped,
        },
    }


def _row_has_payload(row_fields):
    record_id = row_fields.get("record") or ""
    return bool(
        record_id
        or row_fields.get("qty") is not None
        or clean_text(row_fields.get("status"))
    )


def _is_header_row(row, cells):
    if row.get("data-header") in ("1", "true", "yes"):
        return True
    if not cells:
        return False
    th_count = sum(1 for cell in cells if cell.tag == "th")
    if th_count == len(cells):
        return True
    if th_count and th_count >= len(cells) - 1:
        labels = [_cell_text(cell) for cell in cells if cell.tag == "th"]
        return any(_header_field(label) for label in labels)
    return False


def _group_elements(table):
    groups = [child for child in list(table) if child.tag in ("tbody", "thead", "tfoot")]
    if groups:
        return groups
    return [table]


def _build_grid(document_id, page_no, table_index, group_index, group, col_map):
    rows = _direct_rows(group)
    cells_by_group = []
    current = {}
    coverage = []
    for row_index, row in enumerate(rows):
        children = [child for child in list(row) if child.tag in ("td", "th")]
        if not children:
            continue
        carried = {}
        for col, source_cell in list(current.items()):
            if source_cell.row + source_cell.rowspan - 1 >= row_index:
                carried[col] = source_cell
        row_slots = {}
        for col, source_cell in carried.items():
            row_slots[col] = Slot(
                cell=source_cell,
                explicit=False,
                row_offset=row_index - source_cell.row,
                col_offset=0,
            )
        cursor = 0
        for child in children:
            while cursor in row_slots:
                cursor += 1
            requested_rowspan, _ = _row_span_value(child.get("rowspan"), len(rows) - row_index)
            colspan = _span_value(child.get("colspan"))
            requested_colspan = max(1, _parse_positive_int(child.get("colspan"), 1))
            effective_rowspan = min(requested_rowspan, len(rows) - row_index)
            clamped = effective_rowspan < requested_rowspan
            cell_id = "%s:p%d:t%d:g%d:r%d:c%d" % (
                document_id, page_no, table_index, group_index, row_index, cursor,
            )
            source_cell = SourceCell(
                cell_id=cell_id,
                text=_cell_text(child),
                row=row_index,
                col=cursor,
                rowspan=effective_rowspan,
                colspan=colspan,
                requested_rowspan=requested_rowspan,
                requested_colspan=requested_colspan,
                clamped=clamped,
                attributes=_cell_attributes(child),
            )
            if source_cell.attributes:
                source_cell.attributes["_col"] = cursor
            cells_by_group.append(source_cell)
            for offset in range(colspan):
                row_slots[cursor + offset] = Slot(
                    cell=source_cell,
                    explicit=True,
                    row_offset=0,
                    col_offset=offset,
                )
            if effective_rowspan > 1:
                for offset in range(colspan):
                    current[cursor + offset] = source_cell
            cursor += colspan
        for col in list(current):
            source_cell = current[col]
            if source_cell.row + source_cell.rowspan - 1 <= row_index:
                del current[col]
        for col in sorted(row_slots):
            slot = row_slots[col]
            field_name = next((name for name, index in col_map.items() if index == col), None)
            coverage.append({
                "row": row_index,
                "col": col,
                "cell_id": slot.cell.cell_id,
                "cell_anchor": {"row": slot.cell.row, "col": slot.cell.col},
                "cell_text": slot.cell.text,
                "field": field_name,
                "kind": "explicit" if (slot.explicit and slot.row_offset == 0 and slot.col_offset == 0) else "inherited",
                "row_offset": slot.row_offset,
                "col_offset": slot.col_offset,
                "requested_rowspan": slot.cell.requested_rowspan,
                "effective_rowspan": slot.cell.rowspan,
                "requested_colspan": slot.cell.requested_colspan,
                "effective_colspan": slot.cell.colspan,
                "clamped": slot.cell.clamped,
            })
        cells_by_group.append(("__row__", row_index, row_slots))
    grid = Grid(
        document_id=document_id,
        page_no=page_no,
        table_index=table_index,
        group_index=group_index,
        group_id="%s:p%d:t%d:g%d" % (document_id, page_no, table_index, group_index),
        row_count=len(rows),
        cells=[cell for cell in cells_by_group if isinstance(cell, SourceCell)],
        coverage=coverage,
    )
    row_grids = {
        item[1]: item[2] for item in cells_by_group if isinstance(item, tuple)
    }
    return grid, row_grids, rows


def _row_field_sources(row_slots, col_map):
    fields = {}
    explicit_by_field = {}
    for slot in row_slots.values():
        attrs = slot.cell.attributes
        field_candidates = []
        data_field = attrs.get("data-field")
        if data_field:
            candidate = _header_field(data_field)
            if candidate:
                field_candidates.append(candidate)
        for field_name in FIELD_ALIASES:
            attrs_to_check = ["data-%s" % field_name]
            if field_name == "record":
                attrs_to_check.append("data-record-id")
            if field_name == "qty":
                attrs_to_check.append("data-quantity")
            if any(attr in attrs for attr in attrs_to_check):
                field_candidates.append(field_name)
        for field_name in field_candidates:
            explicit_by_field.setdefault(field_name, slot)
    for field_name, col in col_map.items():
        if field_name in explicit_by_field:
            fields[field_name] = _field_trace(field_name, explicit_by_field[field_name], col_map)
            continue
        slot = row_slots.get(col)
        if slot is not None and slot.cell.colspan > 1 and slot.cell.col != col:
            fields[field_name] = {
                "field": field_name,
                "kind": "inherited",
                "value": None,
                "raw": "",
                "cell_id": slot.cell.cell_id,
                "anchor": {"row": slot.cell.row, "col": slot.cell.col},
                "span": {
                    "rowspan": slot.cell.rowspan,
                    "colspan": slot.cell.colspan,
                    "row_offset": slot.row_offset,
                    "col_offset": col - slot.cell.col,
                    "clamped": slot.cell.clamped,
                },
            }
            continue
        if slot is None:
            fields[field_name] = {
                "field": field_name,
                "kind": "blank",
                "value": None,
                "raw": "",
                "cell_id": None,
                "anchor": None,
                "span": None,
            }
        else:
            fields[field_name] = _field_trace(field_name, slot, col_map)
    for field_name, slot in explicit_by_field.items():
        if field_name not in fields:
            fields[field_name] = _field_trace(field_name, slot, col_map)
    return fields


def _withdraw_marker(row, status, row_attrs, status_cell, fields):
    attr_marker = row_attrs.get("data-withdraw") or row_attrs.get("data-withdraw-marker")
    text = normalize_key(status)
    has_text_marker = any(token in text for token in WITHDRAW_TOKENS)
    if not attr_marker and not has_text_marker:
        return None
    target = row_attrs.get("data-target-version")
    if not target and fields:
        target = (fields.get("target_version") or {}).get("value")
    if not target and status_cell is not None:
        target = status_cell.attributes.get("data-target-version")
    if not target:
        match = re.search(
            r"(?:版本|版次|target|withdraw|reversal|v|ver)[\s:：=]*([A-Za-z0-9._\-]+)",
            status or "",
            re.IGNORECASE,
        )
        if match:
            target = match.group(1)
    dedicated = bool(attr_marker)
    if status_cell is not None and (
        status_cell.attributes.get("data-withdraw")
        or status_cell.attributes.get("data-withdraw-marker")
    ):
        dedicated = True
    if text in ("正式撤回", "完整退回"):
        dedicated = True
    return {
        "marker": clean_text(attr_marker) or clean_text(status),
        "marker_text": clean_text(status),
        "has_dedicated_marker": dedicated,
        "target_version": clean_text(target) or None,
    }


def _doc_metadata(root, path, override_received, override_version):
    meta = _meta_map(root)
    received_raw = override_received or _first_meta(meta, ("received-at", "received", "receivedat"))
    version_raw = override_version or _first_meta(
        meta, ("publication-version", "publicationversion", "version", "revision", "signature-version")
    )
    signer_raw = _first_meta(meta, ("publication-signer", "publicationsigner", "signer", "signed-by"))
    signed_at_raw = _first_meta(meta, ("signed-at", "signature-date", "publication-date"))
    kind_raw = _first_meta(meta, ("document-kind", "documentkind", "kind", "page-kind"))
    if not received_raw:
        for candidate in (root, *[child for child in root if child.tag == "body"]):
            if candidate is not None:
                received_raw = received_raw or candidate.get("data-received-at")
                version_raw = version_raw or candidate.get("data-publication-version")
                kind_raw = kind_raw or candidate.get("data-document-kind")
                signer_raw = signer_raw or candidate.get("data-publication-signer")
                signed_at_raw = signed_at_raw or candidate.get("data-signed-at")
    version_declared = bool(version_raw)
    if not version_raw:
        version_raw = "unsigned"
    return {
        "received_at": normalize_time(received_raw) if received_raw else None,
        "version": clean_text(version_raw),
        "version_declared": version_declared,
        "signer": clean_text(signer_raw),
        "signed_at": normalize_time(signed_at_raw) if signed_at_raw else None,
        "document_kind": normalize_kind(kind_raw) if kind_raw else "",
    }


def _explicit_page_number(element):
    for key in ("data-page-number", "data-page", "page-number", "page"):
        value = element.get(key)
        if value:
            return parse_offset(value)
    return None


def _page_numbers(elements, offset):
    """Resolve page labels without treating an earlier span as a new page."""
    result = []
    previous = None
    for index, element in enumerate(elements):
        explicit = _explicit_page_number(element)
        if explicit is not None:
            number = explicit + offset
        elif previous is not None:
            number = previous + 1
        else:
            number = index + 1 + offset
        if previous is not None and number < previous:
            number = previous
        result.append(number)
        previous = number
    return result


def _parse_tables(tables, part, document, meta, source_path, source_sha, col_state, warnings, rows, grids):
    for table_index, table in enumerate(tables):
        groups = _group_elements(table)
        if not col_state:
            col_map = _table_columns(table, [group for group in groups if group.tag == "tbody"], {})
            col_state.update(col_map)
        else:
            col_map = dict(col_state)
        default_page_kind = part.get("page_kind") or document["document_kind"]
        page_cursor = part["page_no"]
        for group_index, group in enumerate(groups):
            if group.tag == "thead":
                continue
            explicit_group_page = _explicit_page_number(group)
            if explicit_group_page is not None:
                group_page_no = explicit_group_page
            elif group.get("data-page-start") in ("1", "true", "yes"):
                group_page_no = page_cursor + 1
            else:
                group_page_no = page_cursor
            part["_last_group_page"] = group_page_no
            page_cursor = group_page_no
            group_page_kind = _extract_page_kind(group, default_page_kind)
            group_page_kind = group_page_kind or default_page_kind
            grid, row_grids, source_rows = _build_grid(
                document["document_id"], group_page_no, table_index, group_index, group, col_map
            )
            grids.append(grid)
            for row_index, row_element in enumerate(source_rows):
                children = [child for child in list(row_element) if child.tag in ("td", "th")]
                if not children:
                    continue
                if _is_header_row(row_element, children):
                    continue
                slots = row_grids.get(row_index, {})
                fields = _row_field_sources(slots, col_map)
                for attr, name in (
                    ("data-region", "region"),
                    ("data-model", "model"),
                    ("data-record", "record"),
                    ("data-record-id", "record"),
                    ("data-qty", "qty"),
                    ("data-quantity", "qty"),
                    ("data-status", "status"),
                ):
                    if attr in row_element.attrib:
                        fields[name] = {
                            "field": name,
                            "kind": "explicit",
                            "value": parse_quantity(row_element.get(attr)) if name == "qty" else clean_text(row_element.get(attr)),
                            "raw": clean_text(row_element.get(attr)),
                            "cell_id": "rowattr:%s:p%d:t%d:g%d:r%d:%s" % (
                                document["document_id"], group_page_no, table_index,
                                group_index, row_index, attr
                            ),
                            "anchor": {"row": row_index, "col": None},
                            "span": None,
                        }
                row_attrs = _row_attributes(row_element)
                status_cell = None
                status_slot = slots.get(col_map.get("status"))
                if status_slot is not None:
                    status_cell = status_slot.cell
                record_id = fields["record"]["value"] or ""
                region = fields["region"]["value"] or ""
                model = fields["model"]["value"] or ""
                qty = fields["qty"]["value"]
                status = fields["status"]["value"] or ""
                if not _row_has_payload({
                    "record": record_id,
                    "qty": qty,
                    "status": status,
                    "region": region,
                    "model": model,
                }):
                    continue
                if not record_id:
                    if not qty and not status:
                        continue
                    record_id = "row:%s:p%d:t%d:g%d:r%d" % (
                        document["document_id"], group_page_no, table_index, group_index, row_index
                    )
                withdrawal = _withdraw_marker(row_element, status, row_attrs, status_cell, fields)
                repeat = _is_repeat_preview(row_element, row_attrs)
                raw = {name: fields[name]["raw"] for name in fields}
                group_kind = group.get("data-page-kind") or row_element.get("data-page-kind")
                if group_kind:
                    group_page_kind = normalize_kind(group_kind)
                row = Row(
                    document_id=document["document_id"],
                    page_no=group_page_no,
                    table_index=table_index,
                    group_index=group_index,
                    row_index=row_index,
                    source_row=row_index + 1,
                    record_id=record_id,
                    region=region,
                    model=model,
                    qty=qty,
                    status=status,
                    fields=fields,
                    raw=raw,
                    page_kind=group_page_kind or "",
                    document_kind=document["document_kind"],
                    received_at=document["received_at"],
                    publication_version=document["version"],
                    version_declared=document["version_declared"],
                    signature_digest=document["signature_digest"],
                    signer=document["signer"],
                    signed_at=document["signed_at"],
                    source_path=source_path,
                    source_sha256=source_sha,
                    is_header=False,
                    is_repeat_preview=repeat,
                    withdrawal=withdrawal,
                    row_attributes=row_attrs,
                )
                rows.append(row)
            if not rows:
                warnings.append("group %s:p%d:t%d:g%d has no data rows" % (
                    document["document_id"], part["page_no"], table_index, group_index
                ))


def _is_repeat_preview(row, row_attrs):
    if row_attrs.get("data-repeat") in ("1", "true", "yes") or row_attrs.get("data-preview") in ("1", "true", "yes"):
        return True
    classes = set(clean_text(row_attrs.get("class")).casefold().split())
    return bool(classes & {"repeat", "preview", "next-page", "nextpage", "continued"})


def parse_source(path, received_at=None, version=None, root=None):
    path = Path(path)
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    document_id = digest[:12]
    tree = html5lib.parse(raw, treebuilder="etree", namespaceHTMLElements=False)
    meta = _doc_metadata(tree, path, received_at, version)
    if not meta["received_at"]:
        stamp = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        meta["received_at"] = stamp.isoformat().replace("+00:00", "Z")
    document = {
        "document_id": document_id,
        "sha256": digest,
        "path": str(path),
        "received_at": meta["received_at"],
        "version": meta["version"],
        "version_declared": meta["version_declared"],
        "signer": meta["signer"],
        "signed_at": meta["signed_at"],
        "document_kind": meta["document_kind"],
        "bytes": len(raw),
    }
    signature_digest = hashlib.sha256(
        ("%s|%s|%s" % (meta["version"], meta["signer"], meta["signed_at"] or "")).encode("utf-8")
    ).hexdigest()[:12]
    document["signature_digest"] = signature_digest
    body = next((child for child in list(tree) if child.tag == "body"), tree)
    page_offset = parse_offset(tree.get("data-page-offset") or body.get("data-page-offset"))
    containers = _page_containers(body)
    parts = []
    if containers:
        numbers = _page_numbers(containers, page_offset)
        for index, container in enumerate(containers):
            inner = [
                other for other in containers
                if other is not container and _contains(container, other)
            ]
            tables = [
                table for table in container.iter("table")
                if not any(_contains(other, table) for other in inner)
            ]
            if not tables:
                continue
            parts.append({
                "page_no": numbers[index],
                "element": container,
                "tables": tables,
                "page_kind": _extract_page_kind(container, meta["document_kind"]),
            })
    else:
        parents = _table_ancestors(body)
        tables = [element for element in body.iter("table") if not _is_in_any_table(element, parents)]
        if len(tables) > 1 and any(table.get("data-page-number") or table.get("data-page") for table in tables):
            numbers = _page_numbers(tables, page_offset)
            for index, table in enumerate(tables):
                parts.append({
                    "page_no": numbers[index],
                    "element": table,
                    "page_kind": _extract_page_kind(table, meta["document_kind"]),
                    "tables": [table],
                })
        else:
            parts.append({
                "page_no": _explicit_page_number(body) if _explicit_page_number(body) is not None else 1 + page_offset,
                "element": body,
                "page_kind": _extract_page_kind(body, meta["document_kind"]),
                "tables": tables,
            })
    rows = []
    grids = []
    warnings = []
    for part in parts:
        part_tables = part.get("tables")
        if part_tables is None:
            part_tables = [
                element for element in part["element"].iter("table")
                if not _is_in_any_table(element, _table_ancestors(part["element"]))
            ]
        _parse_tables(
            part_tables, part, document, meta, str(path), digest, {}, warnings, rows, grids
        )
    doc_pages = []
    for part in parts:
        doc_pages.append({
            "document_id": document_id,
            "page_no": part["page_no"],
            "page_kind": part.get("page_kind") or meta["document_kind"],
            "source_path": str(path),
            "table_count": len(part.get("tables") or []),
        })
    group_pages = sorted({grid.page_no for grid in grids})
    if group_pages:
        for page in doc_pages:
            page["group_page_numbers"] = group_pages
    return {
        "document": document,
        "pages": doc_pages,
        "rows": rows,
        "grids": grids,
        "warnings": warnings,
    }


def coverage_report(grids):
    totals = {"explicit": 0, "inherited": 0}
    by_field = {}
    for grid in grids:
        coverage = grid.coverage if hasattr(grid, "coverage") else grid.get("coverage", [])
        for item in coverage:
            totals[item["kind"]] += 1
            field = item.get("field") or "(unknown)"
            by_field.setdefault(field, {"explicit": 0, "inherited": 0})
            by_field[field][item["kind"]] += 1
    return {"totals": totals, "by_field": by_field}


def convert_sources(sources, root=None):
    """Convert one or more HTML sources to a page/row/grid bundle."""
    root_path = Path(root) if root else Path.cwd()
    documents = []
    pages = []
    rows = []
    grids = []
    warnings = []
    for spec in sources:
        if isinstance(spec, str):
            spec = {"path": spec}
        path = Path(spec["path"])
        result = parse_source(
            path,
            received_at=spec.get("received_at"),
            version=spec.get("version"),
            root=root_path,
        )
        document = result["document"]
        try:
            document["path"] = str(path.resolve().relative_to(root_path.resolve()))
        except ValueError:
            document["path"] = str(path.resolve())
        documents.append(document)
        pages.extend(result["pages"])
        rows.extend(result["rows"])
        grids.extend(result["grids"])
        warnings.extend(result["warnings"])
    for item in rows:
        try:
            item.source_path = str(Path(item.source_path).resolve().relative_to(root_path.resolve()))
        except ValueError:
            item.source_path = str(Path(item.source_path).resolve())
    return {
        "schema": "gsb-pages/v1",
        "root": str(root_path.resolve()),
        "documents": documents,
        "pages": pages,
        "rows": [row.to_dict() for row in rows],
        "grids": [grid.to_dict() for grid in grids],
        "warnings": warnings,
    }
