# -*- coding: utf-8 -*-
# This module is part of the xlrd package, which is released under a
# BSD-style licence.
"""
Ingestion of colour-coded inspection conclusions from old ``.xls`` files.

Old inspection workbooks often use the fill colour of a cell instead of,
or in addition to, written text to record a result.  Two workbooks can use
the same palette index for different colours, and a colour that is a formal
result in one workbook revision may be used only as a note background in the
next revision.

This module resolves a cell's actual RGB colour through the workbook's own
palette before matching it against a rule set, and it keeps that resolution
with every conclusion it records.

The main entry point is :class:`InspectionLedger`::

    ledger = InspectionLedger()
    ledger.add_rule_set(
        factory='A',
        version='2024-01',
        effective_from='2024-01-01',
        rules={'A': {'rgb': (0, 255, 0), 'status': 'pass'}},
    )
    ledger.ingest_workbook('orders.xls', factory='A',
                           work_order='WO-18',
                           observed_at='2024-03-01')
    print(ledger.latest_conclusions())
    print(ledger.conflicts())
    receipt = ledger.issue_receipt(factory='A', work_order='WO-18')

Rule sets are selected by factory and by the date on which a work order was
observed.  Old work orders can therefore be ingested after a rule revision and
still be interpreted with the rules that were in force at the time.  Imports
are order-independent: snapshots are ranked by observation time and a content
digest, never by the order in which ``ingest_workbook`` happened to be called.
"""

from __future__ import print_function

import copy
import datetime
import hashlib
import json
import os
import re
import sys

from .biffh import XL_CELL_BLANK, XL_CELL_EMPTY, XL_CELL_TEXT, XLRDError, UNICODE_LITERAL
from .timemachine import EXCEL_TEXT_TYPES, xrange

__all__ = [
    # states and constants
    'PASS', 'FAIL', 'PENDING', 'UNKNOWN', 'STATUSES', 'Status',
    'ROLE_FORMAL', 'ROLE_NOTE', 'ROLE_DECORATIVE', 'ROLES',
    # errors
    'InspectionError', 'RuleSetError', 'ReceiptError',
    # normalisers
    'normalize_status', 'normalise_status', 'normalize_rgb', 'normalise_rgb',
    'normalize_colour', 'normalize_color', 'rgb_text', 'colour_text',
    'color_text', 'status_from_text',
    # models
    'Rule', 'RuleSet', 'CellFill', 'Conclusion', 'Conflict', 'Receipt',
    'Snapshot', 'ConclusionCollection', 'ConflictCollection',
    # ledger
    'InspectionLedger', 'Ledger', 'ConclusionLedger', 'InspectionRegistry',
    'InspectionBook', 'InspectionLog', 'ConclusionRegister',
    # convenience
    'new_ledger', 'create_ledger', 'build_ledger', 'open_ledger',
    'new_inspection_ledger', 'create_inspection_ledger',
    'inspection_ledger', 'load_ledger',
    'ingest_workbook', 'ingest_workbooks', 'ledger_from_workbooks',
    'read_inspection_conclusions', 'read_conclusions',
    'resolve_cell_fill', 'cell_fill', 'read_cell',
    'resolve_colour', 'resolve_color', 'inspection_conclusion',
    'status_from_fill', 'conclusion_from_cell',
    'palette_colours', 'palette_colors', 'iter_cell_fills',
]

#: A result is positive.
PASS = 'pass'
#: A result is negative.
FAIL = 'fail'
#: The written status and the formal fill colour disagree; both are retained.
PENDING = 'pending'
#: There is not enough information to decide.
UNKNOWN = 'unknown'

STATUSES = (PASS, FAIL, PENDING, UNKNOWN)
POSITIVE_STATUSES = (PASS,)
NEGATIVE_STATUSES = (FAIL,)
POSITIVE = (PASS,)
NEGATIVE = (FAIL,)
REVIEW = (PENDING,)

ROLE_FORMAL = 'formal'
ROLE_NOTE = 'note'
ROLE_DECORATIVE = 'decorative'
ROLES = (ROLE_FORMAL, ROLE_NOTE, ROLE_DECORATIVE)

UNKNOWN_FACTORY = 'unknown'
UNKNOWN_WORK_ORDER = 'unknown'


class InspectionError(XLRDError):
    """Base class for errors raised by :mod:`xlrd.inspection`."""


class RuleSetError(InspectionError):
    """A rule set is malformed or cannot be selected."""


class ReceiptError(InspectionError):
    """A receipt cannot be found or decoded."""


class Status(object):
    """Names for the four result states used by the ledger."""

    PASS = PASS
    FAIL = FAIL
    PENDING = PENDING
    UNKNOWN = UNKNOWN

    APPROVED = PASS
    PASSED = PASS
    OK = PASS
    REJECTED = FAIL
    FAILED = FAIL
    NG = FAIL
    REVIEW = PENDING
    HOLD = PENDING
    UNDECIDED = UNKNOWN


_STATUS_ALIASES = {
    'pass': PASS,
    'passed': PASS,
    'approve': PASS,
    'approved': PASS,
    'accept': PASS,
    'accepted': PASS,
    'ok': PASS,
    'okay': PASS,
    'good': PASS,
    'positive': PASS,
    'true': PASS,
    'yes': PASS,
    'y': PASS,
    '1': PASS,
    u'合格': PASS,
    u'准予入库': PASS,
    u'同意': PASS,
    u'允许': PASS,
    u'放行': PASS,
    u'接收': PASS,
    u'已通过': PASS,
    u'通过': PASS,
    u'正常': PASS,
    u'正': PASS,
    u'是': PASS,
    u'验收通过': PASS,
    u'检验通过': PASS,
    u'接受': PASS,

    'fail': FAIL,
    'failed': FAIL,
    'reject': FAIL,
    'rejected': FAIL,
    'deny': FAIL,
    'denied': FAIL,
    'bad': FAIL,
    'negative': FAIL,
    'false': FAIL,
    'no': FAIL,
    'n': FAIL,
    '0': FAIL,
    u'不合格': FAIL,
    u'不准入库': FAIL,
    u'不同意': FAIL,
    u'拒绝': FAIL,
    u'禁收': FAIL,
    u'不予接收': FAIL,
    u'不通过': FAIL,
    u'未通过': FAIL,
    u'拒收': FAIL,
    u'退回': FAIL,
    u'异常': FAIL,
    u'负': FAIL,
    u'否': FAIL,
    u'检验不合格': FAIL,
    u'验收不合格': FAIL,

    'pending': PENDING,
    'review': PENDING,
    'hold': PENDING,
    'todo': PENDING,
    '待核': PENDING,
    u'待核': PENDING,
    u'待核实': PENDING,
    u'待复查': PENDING,
    u'待处理': PENDING,
    u'挂起': PENDING,
    u'待定': PENDING,
    u'复核': PENDING,
    u'待确认': PENDING,
    u'待审': PENDING,

    'unknown': UNKNOWN,
    'none': UNKNOWN,
    'n/a': UNKNOWN,
    'na': UNKNOWN,
    u'未知': UNKNOWN,
    u'无': UNKNOWN,
    u'未登记': UNKNOWN,
    u'无结论': UNKNOWN,
}

_COLOUR_NAMES = {
    'black': (0, 0, 0),
    'white': (255, 255, 255),
    'red': (255, 0, 0),
    'green': (0, 255, 0),
    'blue': (0, 0, 255),
    'yellow': (255, 255, 0),
    'magenta': (255, 0, 255),
    'cyan': (0, 255, 255),
    'grey': (128, 128, 128),
    'gray': (128, 128, 128),
    'orange': (255, 153, 0),
    'purple': (128, 0, 128),
    'pink': (255, 128, 128),
    u'黑': (0, 0, 0),
    u'黑色': (0, 0, 0),
    u'白': (255, 255, 255),
    u'白色': (255, 255, 255),
    u'红': (255, 0, 0),
    u'红色': (255, 0, 0),
    u'绿': (0, 255, 0),
    u'绿色': (0, 255, 0),
    u'蓝': (0, 0, 255),
    u'蓝色': (0, 0, 255),
    u'黄': (255, 255, 0),
    u'黄色': (255, 255, 0),
}


def _text(value):
    """Return a text value without assuming a particular Python major version."""
    if value is None:
        return UNICODE_LITERAL('')
    if isinstance(value, bytes):
        return value.decode('utf-8', 'replace')
    if isinstance(value, bytearray):
        return bytes(value).decode('utf-8', 'replace')
    if isinstance(value, EXCEL_TEXT_TYPES):
        return value
    if sys.version_info[0] < 3:
        return unicode(value)  # noqa: F821 - Python 2 only
    return str(value)


def _strip_status_punctuation(text):
    return text.strip(u' \t\r\n:：;；,，。.!！?？[]【】()（）')


def normalize_status(value):
    """
    Return one of ``pass``, ``fail``, ``pending`` or ``unknown``.

    ``None`` and unrecognised text return ``None`` rather than ``unknown`` so
    that callers can distinguish "no status written" from "explicitly
    unknown".
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return PASS if value else FAIL
    if isinstance(value, int):
        if value == 1:
            return PASS
        if value == 0:
            return FAIL
    text = _text(value).strip()
    if not text:
        return None
    lowered = _strip_status_punctuation(text.lower())
    lowered = re.sub(u'\\s+', u' ', lowered)
    if lowered in _STATUS_ALIASES:
        return _STATUS_ALIASES[lowered]
    label = re.match(
        u'^(结论|检验结论|检验结果|结果|状态|判定|status|result|verdict|outcome)'
        u'\\s*[:=：]\\s*(.+)$',
        text, re.IGNORECASE,
    )
    if label:
        return normalize_status(label.group(2))
    # "不通过" must be tested before "通过".
    for candidate in (u'不通过', u'不合格', u'未通过', u'检验不合格',
                      u'验收不合格', u'拒收', u'退回', u'待核', u'待定',
                      u'待确认', u'待审'):
        if candidate in text:
            return _STATUS_ALIASES[candidate]
    for candidate in (u'验收通过', u'检验通过', u'已通过', u'通过', u'合格',
                      u'正常'):
        if candidate in text:
            return PASS
    first = lowered.split()[0] if lowered.split() else u''
    return _STATUS_ALIASES.get(first)


# Public spellings used by callers from either locale.
normalise_status = normalize_status
normalize_status_value = normalize_status
status_value = normalize_status
status_of = normalize_status


def status_from_text(value):
    """Extract an explicit status from a cell's text, if it contains one."""
    if value is None:
        return None
    text = _text(value).strip()
    if not text:
        return None
    direct = normalize_status(text)
    if direct is not None:
        if (len(text) <= 80 or
                text.lower().startswith((
                    u'结论', u'检验结论', u'检验结果', u'结果', u'状态',
                    u'判定', 'status', 'result', 'verdict', 'outcome'))):
            return direct
    return None


_DATE_FORMATS = (
    '%Y-%m-%d', '%Y/%m/%d', '%Y.%m.%d', '%Y%m%d',
    '%Y-%m-%d %H:%M:%S', '%Y/%m/%d %H:%M:%S',
    '%Y-%m-%dT%H:%M:%S', '%Y-%m-%dT%H:%M:%S.%f',
)


def _as_datetime(value):
    """Coerce dates, Excel serials and ISO-ish strings to a naive datetime."""
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, datetime.date):
        return datetime.datetime(value.year, value.month, value.day)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            from .xldate import xldate_as_datetime
            return xldate_as_datetime(value, 0)
        except Exception:
            return None
    text = _text(value).strip()
    if not text:
        return None
    if text.endswith('Z'):
        text = text[:-1]
    if len(text) > 10 and ('+' in text[10:] or '-' in text[10:]):
        text = text[:10]
    for fmt in _DATE_FORMATS:
        try:
            return datetime.datetime.strptime(text, fmt)
        except ValueError:
            pass
    pieces = [int(p) for p in re.split(r'[^0-9]+', text) if p]
    if 3 <= len(pieces) <= 6:
        try:
            return datetime.datetime(*pieces)
        except ValueError:
            pass
    return None


def _datetime_text(value):
    value = _as_datetime(value)
    if value is None:
        return None
    return value.isoformat()


def _version_key(value):
    """Natural ordering for revision labels such as ``v2`` or ``2024-01``."""
    if value is None:
        return ((0, 0),)
    text = _text(value).strip()
    if not text:
        return ((0, 0),)
    pieces = re.split(r'([0-9]+)', text.lower())
    key = []
    for piece in pieces:
        if not piece:
            continue
        if piece.isdigit():
            key.append((1, int(piece)))
        else:
            key.append((2, piece))
    return tuple(key) or ((0, 0),)


_RGB_RE = re.compile(
    r'^(?:#|0x)?([0-9a-fA-F]{6})$|'
    r'^rgb\s*\(\s*([0-9]+)\s*,\s*([0-9]+)\s*,\s*([0-9]+)\s*\)$'
)


def normalize_rgb(value):
    """Convert a colour description to an ``(r, g, b)`` tuple or ``None``."""
    if value is None:
        return None
    if isinstance(value, (tuple, list)) and len(value) == 3:
        try:
            rgb = tuple(int(v) for v in value)
        except (TypeError, ValueError):
            return None
        if all(0 <= v <= 255 for v in rgb):
            return rgb
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        if 0 <= value <= 0xFFFFFF:
            return ((value >> 16) & 0xFF, (value >> 8) & 0xFF, value & 0xFF)
        return None
    text = _text(value).strip()
    lowered = text.lower()
    if lowered in _COLOUR_NAMES:
        return _COLOUR_NAMES[lowered]
    match = _RGB_RE.match(text)
    if not match:
        # Also accept "rgb: 255, 0, 0" with a label.
        match = re.match(
            r'^(?:rgb|colour|color)\s*[:=]\s*([0-9]+)\s*,\s*([0-9]+)\s*,\s*([0-9]+)$',
            text, re.IGNORECASE,
        )
        if match:
            rgb = tuple(int(match.group(i)) for i in (1, 2, 3))
            if all(0 <= v <= 255 for v in rgb):
                return rgb
        return None
    if match.group(1):
        number = int(match.group(1), 16)
        return ((number >> 16) & 0xFF, (number >> 8) & 0xFF, number & 0xFF)
    rgb = tuple(int(match.group(i)) for i in (2, 3, 4))
    if all(0 <= v <= 255 for v in rgb):
        return rgb
    return None


normalise_rgb = normalize_rgb
normalize_colour = normalize_rgb
normalize_color = normalize_rgb
colour_from = normalize_rgb
color_from = normalize_rgb


def rgb_text(rgb):
    """Return a colour as ``#RRGGBB``, or ``None``."""
    rgb = normalize_rgb(rgb)
    if rgb is None:
        return None
    return '#%02X%02X%02X' % rgb


colour_text = rgb_text
color_text = rgb_text
hex_colour = rgb_text
hex_color = rgb_text


class Rule(object):
    """One entry in a factory's colour/result lookup table."""

    def __init__(self, label=None, rgb=None, color=None, colour=None,
                 colour_index=None, color_index=None, palette_index=None,
                 index=None, status=None, result=None, role=None,
                 note=False, decorative=False, metadata=None):
        self.label = None if label is None else _text(label)
        resolved_rgb = None
        for candidate in (rgb, color, colour):
            if candidate is not None:
                resolved_rgb = normalize_rgb(candidate)
                if resolved_rgb is not None:
                    break
        if resolved_rgb is None and label is not None:
            resolved_rgb = normalize_rgb(label)
        self.rgb = resolved_rgb
        idx = colour_index
        for candidate in (color_index, palette_index, index):
            if idx is None and candidate is not None:
                idx = candidate
        self.colour_index = None if idx is None else int(idx)
        self.palette_index = self.colour_index
        if note or role == ROLE_NOTE:
            self.role = ROLE_NOTE
        elif decorative or role == ROLE_DECORATIVE:
            self.role = ROLE_DECORATIVE
        else:
            self.role = ROLE_FORMAL
        resolved_status = status if status is not None else result
        self.status = normalize_status(resolved_status)
        if self.status is not None and self.status not in STATUSES:
            raise RuleSetError('Unknown rule status %r' % (resolved_status,))
        if self.role == ROLE_FORMAL and self.status is None:
            self.status = UNKNOWN
        self.metadata = copy.deepcopy(metadata) if metadata else {}

    @property
    def is_formal(self):
        return self.role == ROLE_FORMAL and self.status in (PASS, FAIL)

    @property
    def formal(self):
        return self.is_formal

    @property
    def decorative(self):
        return self.is_decorative

    @property
    def colour(self):
        return self.rgb

    @property
    def color(self):
        return self.rgb

    @property
    def hex(self):
        return rgb_text(self.rgb)

    @property
    def is_decorative(self):
        return self.role in (ROLE_NOTE, ROLE_DECORATIVE)

    def matches(self, palette_index=None, rgb=None, text=None,
                pattern_index=None, background_index=None):
        if self.rgb is not None:
            if rgb is None or tuple(rgb) != tuple(self.rgb):
                return False
            return True
        if self.colour_index is not None:
            indexes = [i for i in (palette_index, pattern_index, background_index)
                       if i is not None]
            if not indexes:
                return False
            return any(int(i) == self.colour_index for i in indexes)
        if self.label is not None and text is not None:
            return _text(text).strip().lower() == self.label.strip().lower()
        return False

    def as_dict(self):
        return {
            'label': self.label,
            'rgb': list(self.rgb) if self.rgb is not None else None,
            'colour_index': self.colour_index,
            'status': self.status,
            'role': self.role,
            'metadata': copy.deepcopy(self.metadata),
        }

    @classmethod
    def from_dict(cls, data):
        return cls(
            label=data.get('label'),
            rgb=data.get('rgb'),
            colour_index=data.get('colour_index'),
            status=data.get('status'),
            role=data.get('role'),
            metadata=data.get('metadata'),
        )

    def __repr__(self):
        return 'Rule(label=%r, rgb=%r, colour_index=%r, status=%r, role=%r)' % (
            self.label, self.rgb, self.colour_index, self.status, self.role,
        )


def _looks_like_status(value):
    if isinstance(value, bool):
        return True
    return normalize_status(value) is not None


def _looks_like_rgb(value):
    return normalize_rgb(value) is not None


def _rule_from_spec(label, spec):
    if isinstance(spec, Rule):
        if spec.label is None and label is not None:
            spec = copy.deepcopy(spec)
            spec.label = _text(label)
        return spec
    if isinstance(spec, dict):
        data = dict(spec)
        data.setdefault('label', label)
        return Rule(**data)
    if isinstance(spec, (tuple, list)):
        pieces = list(spec)
        # A bare (r, g, b) triple: the key supplies the status.
        if len(pieces) == 3 and all(isinstance(v, int) for v in pieces):
            return Rule(label=label, rgb=pieces, status=normalize_status(label))
        if len(pieces) >= 2 and _looks_like_status(pieces[0]) and _looks_like_rgb(pieces[1]):
            role = pieces[2] if len(pieces) > 2 else None
            return Rule(label=label, rgb=pieces[1], status=pieces[0], role=role)
        if len(pieces) >= 2 and _looks_like_rgb(pieces[0]) and _looks_like_status(pieces[1]):
            role = pieces[2] if len(pieces) > 2 else None
            return Rule(label=label, rgb=pieces[0], status=pieces[1], role=role)
        if len(pieces) == 2 and isinstance(pieces[0], int) and _looks_like_status(pieces[1]):
            return Rule(label=label, colour_index=pieces[0], status=pieces[1])
        if len(pieces) == 1:
            return _rule_from_spec(label, pieces[0])
        raise RuleSetError('Cannot interpret rule %r: %r' % (label, spec))
    if _looks_like_rgb(spec):
        # e.g. rules={'pass': '#00FF00'}.
        return Rule(label=label, rgb=spec, status=normalize_status(label))
    return Rule(label=label, status=spec)


def _parse_rules(rules=None, colors=None, colours=None, statuses=None,
                 results=None, role=None, label=None):
    """Parse the shapes a convenient rule table can take."""
    if rules is None:
        rules = {}
    if isinstance(rules, RuleSet):
        return [Rule.from_dict(r.as_dict()) for r in rules.rules]
    result_rules = []
    color_map = colors if colors is not None else colours
    status_map = statuses if statuses is not None else results

    if isinstance(rules, (list, tuple)):
        for item in rules:
            if isinstance(item, Rule):
                result_rules.append(item)
            elif isinstance(item, dict):
                result_rules.append(Rule(**item))
            elif isinstance(item, (tuple, list)) and len(item) == 2:
                result_rules.append(_rule_from_spec(item[0], item[1]))
            else:
                raise RuleSetError('Cannot interpret rule entry %r' % (item,))

    elif isinstance(rules, dict):
        color_map = dict(color_map or {})
        status_map = dict(status_map or {})
        keys_seen = set()
        for key, spec in rules.items():
            keys_seen.add(key)
            if isinstance(key, tuple) and len(key) == 3 and all(
                    isinstance(v, int) for v in key):
                rule = _rule_from_spec(None, spec)
                if rule.rgb is None:
                    rule.rgb = key
                if rule.label is None:
                    rule.label = rgb_text(key)
                if role is not None and rule.role == ROLE_FORMAL and spec_is_empty(spec):
                    rule.role = role
                result_rules.append(rule)
            elif isinstance(key, int) and not isinstance(key, bool):
                rule = _rule_from_spec(None, spec)
                if rule.colour_index is None:
                    rule.colour_index = key
                    rule.palette_index = key
                result_rules.append(rule)
            else:
                rule = _rule_from_spec(_text(key), spec)
                if rule.label is None:
                    rule.label = _text(key)
                if rule.role == ROLE_FORMAL and role is not None:
                    rule.role = role
                result_rules.append(rule)
        for key, rgb in color_map.items():
            if key in keys_seen:
                continue
            result_rules.append(Rule(label=_text(key), rgb=rgb,
                                     status=status_map.get(key), role=role))
        for key, status in status_map.items():
            if key in keys_seen or key in color_map:
                continue
            result_rules.append(Rule(label=_text(key), status=status,
                                     role=role))
    else:
        raise RuleSetError('A rule table must be a mapping or a list')

    if label is not None:
        for rule in result_rules:
            if rule.label is None:
                rule.label = _text(label)
    if not result_rules:
        raise RuleSetError('A rule set needs at least one rule')
    return result_rules


def spec_is_empty(spec):
    return spec is None or (isinstance(spec, dict) and not spec)


class RuleSet(object):
    """
    The colour/result lookup table for one factory and revision.

    Rule tables may be mappings or lists.  A mapping can be keyed by a
    status name, by an RGB tuple or by a palette index; values may be an RGB
    tuple, a status, a dict with ``rgb``/``status``/``role`` keys, or a
    ``(status, rgb)`` pair.  Rules with ``role='note'`` or
    ``role='decorative'`` describe fills which are never formal results.
    """

    def __init__(self, factory=None, version=None, rules=None,
                 effective_from=None, effective_to=None, colors=None,
                 colours=None, statuses=None, results=None, role=None,
                 label=None, metadata=None, **kwargs):
        if factory is None:
            factory = kwargs.pop('factory_name', kwargs.pop('factory_id', None))
        if version is None:
            version = kwargs.pop('revision', kwargs.pop('version_label', None))
        if effective_from is None:
            effective_from = kwargs.pop('valid_from', kwargs.pop('start', None))
            if effective_from is None:
                effective_from = kwargs.pop('from_date', kwargs.pop(
                    'start_date', kwargs.pop('applies_from', kwargs.pop(
                        'since', kwargs.pop('date_from', None)))))
        if effective_to is None:
            effective_to = kwargs.pop('valid_to', kwargs.pop('end', None))
            if effective_to is None:
                effective_to = kwargs.pop('to_date', kwargs.pop(
                    'end_date', kwargs.pop('applies_to', kwargs.pop(
                        'until', kwargs.pop('date_to', None)))))
        if rules is None:
            rules = kwargs.pop('table', kwargs.pop('mapping', kwargs.pop(
                'rule_table', kwargs.pop('color_table', None))))
        if rules is None and (colors is not None or colours is not None):
            rules = {}
        self.factory = None if factory is None else _text(factory)
        self.version = version
        self.effective_from = _as_datetime(effective_from)
        self.effective_to = _as_datetime(effective_to)
        self.metadata = copy.deepcopy(metadata) if metadata else {}
        self.rules = _parse_rules(rules, colors, colours, statuses, results,
                                  role, label)

    @property
    def plant(self):
        return self.factory

    @property
    def revision(self):
        return self.version

    @property
    def valid_from(self):
        return self.effective_from

    @property
    def valid_to(self):
        return self.effective_to

    def lookup(self, **kwargs):
        return self.match(**kwargs)

    @property
    def revision_key(self):
        return (_version_key(self.version),
                self.effective_from or datetime.datetime.min,
                self.effective_to or datetime.datetime.max,
                tuple(sorted(r.label or '' for r in self.rules)))

    def covers(self, observed_at):
        observed_at = _as_datetime(observed_at)
        if self.effective_from is not None:
            if observed_at is None or observed_at < self.effective_from:
                return False
        if self.effective_to is not None:
            if observed_at is None or observed_at > self.effective_to:
                return False
        return True

    def match(self, palette_index=None, rgb=None, text=None,
              pattern_index=None, background_index=None):
        candidates = []
        for rule in self.rules:
            if rule.matches(palette_index, rgb, text,
                            pattern_index=pattern_index,
                            background_index=background_index):
                score = 0
                if rule.rgb is not None:
                    score += 4
                if rule.colour_index is not None and palette_index is not None:
                    if int(rule.colour_index) == int(palette_index):
                        score += 2
                if rule.label is not None and text is not None:
                    if _text(text).strip().lower() == rule.label.strip().lower():
                        score += 1
                candidates.append((score, rule))
        if not candidates:
            return None
        candidates.sort(key=lambda item: (-item[0], item[1].label or '',
                                          item[1].colour_index
                                          if item[1].colour_index is not None else -1,
                                          str(item[1].rgb)))
        return candidates[0][1]

    def as_dict(self):
        return {
            'factory': self.factory,
            'version': self.version,
            'effective_from': _datetime_text(self.effective_from),
            'effective_to': _datetime_text(self.effective_to),
            'rules': [rule.as_dict() for rule in self.rules],
            'metadata': copy.deepcopy(self.metadata),
        }

    @classmethod
    def from_dict(cls, data):
        return cls(
            factory=data.get('factory'),
            version=data.get('version'),
            effective_from=data.get('effective_from'),
            effective_to=data.get('effective_to'),
            rules=[Rule.from_dict(r) for r in data.get('rules', [])],
            metadata=data.get('metadata'),
        )

    def __repr__(self):
        return 'RuleSet(factory=%r, version=%r, effective_from=%r, rules=%d)' % (
            self.factory, self.version, self.effective_from, len(self.rules),
        )


class CellFill(object):
    """A cell's fill as resolved through its workbook's palette."""

    __slots__ = [
        'sheet', 'sheet_index', 'rowx', 'colx', 'xf_index', 'fill_pattern',
        'pattern_colour_index', 'background_colour_index', 'colour_index',
        'palette_index', 'rgb', 'colour', 'color', 'hex', 'has_text',
        'has_note', 'text', 'explicit_status',
    ]

    def __init__(self, sheet, sheet_index, rowx, colx, xf_index,
                 fill_pattern=None, pattern_colour_index=None,
                 background_colour_index=None, colour_index=None,
                 palette_index=None, rgb=None, has_text=False,
                 has_note=False, text=None):
        self.sheet = sheet
        self.sheet_index = sheet_index
        self.rowx = rowx
        self.colx = colx
        self.xf_index = xf_index
        self.fill_pattern = fill_pattern
        self.pattern_colour_index = pattern_colour_index
        self.background_colour_index = background_colour_index
        self.colour_index = colour_index
        self.palette_index = palette_index
        self.rgb = rgb
        self.colour = rgb
        self.color = rgb
        self.hex = rgb_text(rgb)
        self.has_text = has_text
        self.has_note = has_note
        self.text = text
        self.explicit_status = None

    @property
    def cellname(self):
        return '%s%d' % (self.column_name(), self.rowx + 1)

    @property
    def address(self):
        return self.cellname

    def column_name(self):
        colx = self.colx
        name = u''
        alphabet = u'ABCDEFGHIJKLMNOPQRSTUVWXYZ'
        while True:
            colx, rem = divmod(colx, 26)
            name = alphabet[rem] + name
            if not colx:
                return name
            colx -= 1

    @property
    def is_filled(self):
        return bool(self.fill_pattern) and self.rgb is not None

    @property
    def is_blank(self):
        return not self.has_text

    @property
    def formal_rgb(self):
        return self.rgb

    def status(self):
        return status_from_text(self.text) if self.has_text else None

    def as_dict(self):
        return {
            'sheet': self.sheet,
            'sheet_index': self.sheet_index,
            'rowx': self.rowx,
            'colx': self.colx,
            'cell': self.cellname,
            'xf_index': self.xf_index,
            'fill_pattern': self.fill_pattern,
            'pattern_colour_index': self.pattern_colour_index,
            'background_colour_index': self.background_colour_index,
            'colour_index': self.colour_index,
            'palette_index': self.palette_index,
            'rgb': list(self.rgb) if self.rgb is not None else None,
            'colour': list(self.rgb) if self.rgb is not None else None,
            'hex': self.hex,
            'has_text': self.has_text,
            'has_note': self.has_note,
        }

    def __repr__(self):
        return 'CellFill(%r!%s, index=%r, rgb=%r, text=%r)' % (
            self.sheet, self.cellname, self.palette_index, self.rgb,
            self.text if self.has_text else None,
        )


class Conclusion(object):
    """
    One interpreted cell of one workbook snapshot.

    A conclusion keeps the facts that were true when the workbook was read:
    the workbook, sheet, cell, XF index, palette index and resolved RGB,
    together with the rule set that gave it its official meaning.
    """

    def __init__(self, factory=None, work_order=None, observed_at=None,
                 workbook=None, workbook_path=None, workbook_digest=None,
                 sheet=None, sheet_index=None, rowx=None, colx=None,
                 cellname=None, cell=None, xf_index=None, fill_pattern=None,
                 palette_index=None, colour_index=None,
                 pattern_colour_index=None, background_colour_index=None,
                 rgb=None, hex=None, colour=None, color=None,
                 explicit_status=None,
                 formal_status=None, pending_status=None, status=UNKNOWN,
                 role=None, conflict=False, source=None, rule_label=None,
                 rule=None, rule_set_version=None,
                 rule_set_effective_from=None,
                 rule_set_effective_to=None, official=None, metadata=None,
                 **kwargs):
        self.factory = factory
        self.work_order = work_order
        self.observed_at = _datetime_text(observed_at)
        self.workbook = workbook
        self.workbook_path = workbook_path
        self.workbook_digest = workbook_digest
        self.sheet = sheet
        self.sheet_index = sheet_index
        self.rowx = rowx
        self.colx = colx
        self.cellname = cellname if cellname is not None else cell
        self.xf_index = xf_index
        self.fill_pattern = fill_pattern
        self.palette_index = palette_index
        self.colour_index = colour_index if colour_index is not None else palette_index
        self.pattern_colour_index = pattern_colour_index
        self.background_colour_index = background_colour_index
        self.rgb = normalize_rgb(rgb)
        if self.rgb is None:
            self.rgb = normalize_rgb(colour if colour is not None else color)
        self.colour = self.rgb
        self.color = self.rgb
        self.hex = hex or rgb_text(self.rgb)
        self.explicit_status = explicit_status
        self.formal_status = formal_status
        self.pending_status = pending_status
        self.status = status
        self.role = role
        self.conflict = bool(conflict)
        self.source = source
        self.rule_label = rule_label if rule_label is not None else rule
        self.rule_set_version = rule_set_version
        self.rule_set_effective_from = _datetime_text(rule_set_effective_from)
        self.rule_set_effective_to = _datetime_text(rule_set_effective_to)
        self.official = official
        self.metadata = copy.deepcopy(metadata) if metadata else {}
        if self.cellname is None and rowx is not None and colx is not None:
            self.cellname = '%s%d' % (_column_name(colx), rowx + 1)
        if self.hex is None and self.rgb is not None:
            self.hex = rgb_text(self.rgb)

    @property
    def address(self):
        return self.cellname

    @property
    def palette_rgb(self):
        return self.rgb

    @property
    def resolved_colour(self):
        return self.rgb

    @property
    def resolved_color(self):
        return self.rgb

    @property
    def is_conflict(self):
        return self.conflict

    @property
    def needs_review(self):
        return self.status == PENDING or self.conflict

    @property
    def rule(self):
        return self.official

    @property
    def official_rule(self):
        return self.official

    @property
    def criterion(self):
        return self.official

    @property
    def criteria(self):
        return self.official

    @property
    def provenance(self):
        return {
            'workbook': self.workbook,
            'workbook_path': self.workbook_path,
            'workbook_digest': self.workbook_digest,
            'sheet': self.sheet,
            'cell': self.cellname,
            'rowx': self.rowx,
            'colx': self.colx,
            'rgb': list(self.rgb) if self.rgb is not None else None,
            'palette_index': self.palette_index,
            'official': copy.deepcopy(self.official),
            'rule_set_version': self.rule_set_version,
            'rule_set_effective_from': self.rule_set_effective_from,
            'rule_set_effective_to': self.rule_set_effective_to,
            'observed_at': self.observed_at,
        }

    @property
    def trace(self):
        return self.provenance

    def get(self, key, default=None):
        return self.as_dict().get(key, default)

    def keys(self):
        return self.as_dict().keys()

    def items(self):
        return self.as_dict().items()

    def __getitem__(self, key):
        return self.as_dict()[key]

    def key(self):
        return (self.factory, self.work_order, self.workbook_digest,
                self.sheet_index, self.rowx, self.colx)

    def sort_key(self):
        return (
            _datetime_text(self.observed_at) or '',
            _version_key(self.rule_set_version),
            self.workbook_digest or '',
            self.sheet_index if self.sheet_index is not None else -1,
            self.rowx if self.rowx is not None else -1,
            self.colx if self.colx is not None else -1,
            self.cellname or '',
        )

    def as_dict(self):
        return {
            'factory': self.factory,
            'work_order': self.work_order,
            'observed_at': self.observed_at,
            'workbook': self.workbook,
            'workbook_path': self.workbook_path,
            'workbook_digest': self.workbook_digest,
            'sheet': self.sheet,
            'sheet_index': self.sheet_index,
            'rowx': self.rowx,
            'colx': self.colx,
            'cell': self.cellname,
            'xf_index': self.xf_index,
            'fill_pattern': self.fill_pattern,
            'palette_index': self.palette_index,
            'colour_index': self.colour_index,
            'pattern_colour_index': self.pattern_colour_index,
            'background_colour_index': self.background_colour_index,
            'rgb': list(self.rgb) if self.rgb is not None else None,
            'hex': self.hex,
            'explicit_status': self.explicit_status,
            'formal_status': self.formal_status,
            'pending_status': self.pending_status,
            'status': self.status,
            'role': self.role,
            'conflict': self.conflict,
            'source': self.source,
            'rule': self.rule_label,
            'rule_set_version': self.rule_set_version,
            'rule_set_effective_from': self.rule_set_effective_from,
            'rule_set_effective_to': self.rule_set_effective_to,
            'official': copy.deepcopy(self.official) if self.official else None,
            'metadata': copy.deepcopy(self.metadata),
        }

    @classmethod
    def from_dict(cls, data):
        return cls(**data)

    def __repr__(self):
        return 'Conclusion(%r/%r %s!%s status=%r explicit=%r formal=%r rgb=%r)' % (
            self.factory, self.work_order, self.sheet or '?',
            self.cellname or '?', self.status, self.explicit_status,
            self.formal_status, self.rgb,
        )


class Conflict(object):
    """
    A cell whose written status and formal fill colour point in opposite
    directions.  Both readings are kept; the cell is listed for manual review.

    ``explicit_status`` holds the written value and ``formal_status`` the
    value derived from the fill colour and the rule set.  ``status`` is
    ``pending`` so the row is visible to a reviewer without losing either
    reading.
    """

    def __init__(self, conclusion=None, factory=None, work_order=None,
                 sheet=None, sheet_index=None, rowx=None, colx=None,
                 cellname=None, cell=None, explicit_status=None, formal_status=None,
                 status=PENDING, rgb=None, palette_index=None,
                 workbook=None, workbook_digest=None, observed_at=None,
                 rule_set_version=None, reason=None, metadata=None,
                 hex=None, colour=None, color=None, **kwargs):
        self.conclusion = conclusion
        self.factory = factory
        self.work_order = work_order
        self.sheet = sheet
        self.sheet_index = sheet_index
        self.rowx = rowx
        self.colx = colx
        self.cellname = cellname if cellname is not None else cell
        self.explicit_status = explicit_status
        self.formal_status = formal_status
        self.status = status
        self.rgb = normalize_rgb(rgb)
        if self.rgb is None:
            self.rgb = normalize_rgb(colour if colour is not None else color)
        self.colour = self.rgb
        self.color = self.rgb
        self.hex = rgb_text(self.rgb)
        self.palette_index = palette_index
        self.workbook = workbook
        self.workbook_digest = workbook_digest
        self.observed_at = _datetime_text(observed_at)
        self.rule_set_version = rule_set_version
        self.reason = reason or 'explicit status and formal fill colour disagree'
        self.metadata = copy.deepcopy(metadata) if metadata else {}
        if conclusion is not None:
            self.factory = factory if factory is not None else conclusion.factory
            self.work_order = (work_order if work_order is not None
                               else conclusion.work_order)
            self.sheet = sheet if sheet is not None else conclusion.sheet
            self.sheet_index = (sheet_index if sheet_index is not None
                                else conclusion.sheet_index)
            self.rowx = rowx if rowx is not None else conclusion.rowx
            self.colx = colx if colx is not None else conclusion.colx
            self.cellname = cellname if cellname is not None else conclusion.cellname
            self.explicit_status = (explicit_status if explicit_status is not None
                                    else conclusion.explicit_status)
            self.formal_status = (formal_status if formal_status is not None
                                  else conclusion.formal_status)
            self.status = status if status is not None else conclusion.pending_status or PENDING
            self.rgb = normalize_rgb(rgb if rgb is not None else conclusion.rgb)
            self.colour = self.rgb
            self.color = self.rgb
            self.hex = rgb_text(self.rgb)
            self.palette_index = (palette_index if palette_index is not None
                                  else conclusion.palette_index)
            self.workbook = workbook if workbook is not None else conclusion.workbook
            self.workbook_digest = (workbook_digest if workbook_digest is not None
                                    else conclusion.workbook_digest)
            self.observed_at = (observed_at if observed_at is not None
                                else conclusion.observed_at)
            self.rule_set_version = (rule_set_version if rule_set_version is not None
                                     else conclusion.rule_set_version)

    @property
    def kind(self):
        return 'status_conflict'

    @property
    def provenance(self):
        if self.conclusion is not None:
            return self.conclusion.provenance
        return {
            'workbook': self.workbook,
            'sheet': self.sheet,
            'cell': self.cellname,
            'rgb': list(self.rgb) if self.rgb is not None else None,
            'palette_index': self.palette_index,
            'observed_at': self.observed_at,
            'rule_set_version': self.rule_set_version,
        }

    @property
    def official(self):
        return self.conclusion.official if self.conclusion is not None else None

    @property
    def criterion(self):
        return self.official

    @property
    def criteria(self):
        return self.official

    @classmethod
    def from_dict(cls, data):
        return cls(**dict(data))

    @property
    def key(self):
        return (self.factory, self.work_order, self.workbook_digest,
                self.sheet_index, self.rowx, self.colx)

    def get(self, key, default=None):
        return self.as_dict().get(key, default)

    def keys(self):
        return self.as_dict().keys()

    def items(self):
        return self.as_dict().items()

    def __getitem__(self, key):
        return self.as_dict()[key]

    def as_dict(self):
        return {
            'factory': self.factory,
            'work_order': self.work_order,
            'sheet': self.sheet,
            'sheet_index': self.sheet_index,
            'rowx': self.rowx,
            'colx': self.colx,
            'cell': self.cellname,
            'explicit_status': self.explicit_status,
            'formal_status': self.formal_status,
            'status': self.status,
            'rgb': list(self.rgb) if self.rgb is not None else None,
            'hex': self.hex,
            'palette_index': self.palette_index,
            'workbook': self.workbook,
            'workbook_digest': self.workbook_digest,
            'observed_at': self.observed_at,
            'rule_set_version': self.rule_set_version,
            'reason': self.reason,
            'metadata': copy.deepcopy(self.metadata),
        }

    def __repr__(self):
        return 'Conflict(%r/%r %s!%s explicit=%r formal=%r)' % (
            self.factory, self.work_order, self.sheet or '?',
            self.cellname or '?', self.explicit_status, self.formal_status,
        )


def _column_name(colx):
    name = u''
    alphabet = u'ABCDEFGHIJKLMNOPQRSTUVWXYZ'
    colx = int(colx)
    while True:
        colx, rem = divmod(colx, 26)
        name = alphabet[rem] + name
        if not colx:
            return name
        colx -= 1


class Receipt(object):
    """
    A reopened description of conclusions as they stood for one work order.

    A receipt is a plain-JSON object.  It can be handed back to
    :meth:`InspectionLedger.open_receipt` after the ledger has seen new
    imports, and it continues to report the historical conclusions it was
    issued for.
    """

    def __init__(self, receipt_id=None, factory=None, work_order=None,
                 issued_at=None, snapshot_digest=None, conclusions=None,
                 conflicts=None, status=None, version=None, metadata=None):
        self.receipt_id = receipt_id
        self.factory = factory
        self.work_order = work_order
        self.issued_at = _datetime_text(issued_at)
        self.snapshot_digest = snapshot_digest
        self.conclusions = list(conclusions or [])
        self.conflicts = list(conflicts or [])
        self.status = status
        self.version = version
        self.metadata = copy.deepcopy(metadata) if metadata else {}

    def conclusion_dicts(self):
        return [c.as_dict() if hasattr(c, 'as_dict') else c
                for c in self.conclusions]

    def conflict_dicts(self):
        return [c.as_dict() if hasattr(c, 'as_dict') else c
                for c in self.conflicts]

    @property
    def receipt(self):
        return self.receipt_id

    @property
    def id(self):
        return self.receipt_id

    def as_dict(self):
        return {
            'receipt_id': self.receipt_id,
            'factory': self.factory,
            'work_order': self.work_order,
            'issued_at': self.issued_at,
            'snapshot_digest': self.snapshot_digest,
            'conclusions': self.conclusion_dicts(),
            'conflicts': self.conflict_dicts(),
            'status': self.status,
            'version': self.version,
            'metadata': copy.deepcopy(self.metadata),
        }

    to_dict = as_dict

    def to_json(self, **kwargs):
        kwargs.setdefault('sort_keys', True)
        kwargs.setdefault('ensure_ascii', False)
        return json.dumps(self.as_dict(), **kwargs)

    @classmethod
    def from_dict(cls, data):
        conclusions = [Conclusion.from_dict(c) if isinstance(c, dict) else c
                       for c in data.get('conclusions', [])]
        conflicts = [Conflict.from_dict(c) if isinstance(c, dict) else c
                     for c in data.get('conflicts', [])]
        return cls(
            receipt_id=data.get('receipt_id') or data.get('id'),
            factory=data.get('factory'),
            work_order=data.get('work_order'),
            issued_at=data.get('issued_at'),
            snapshot_digest=data.get('snapshot_digest'),
            conclusions=conclusions,
            conflicts=conflicts,
            status=data.get('status'),
            version=data.get('version'),
            metadata=data.get('metadata'),
        )

    @classmethod
    def from_json(cls, value):
        return cls.from_dict(json.loads(value))

    def __repr__(self):
        return 'Receipt(%r, factory=%r, work_order=%r, conclusions=%d)' % (
            self.receipt_id, self.factory, self.work_order, len(self.conclusions),
        )


class Snapshot(object):
    """The conclusions read from one workbook under one rule set."""

    def __init__(self, factory=None, work_order=None, version=None,
                 observed_at=None, workbook=None, workbook_path=None,
                 workbook_digest=None, rule_set=None, conclusions=None,
                 conflicts=None, source=None, metadata=None):
        self.factory = factory
        self.work_order = work_order
        self.version = version
        self.observed_at = _datetime_text(observed_at)
        self.workbook = workbook
        self.workbook_path = workbook_path
        self.workbook_digest = workbook_digest
        self.rule_set = rule_set
        self.conclusions = list(conclusions or [])
        self.conflicts = list(conflicts or [])
        self.source = source
        self.metadata = copy.deepcopy(metadata) if metadata else {}

    @property
    def key(self):
        return self.factory, self.work_order

    def sort_key(self):
        return (self.observed_at or '',
                _version_key(self.version),
                self.workbook_digest or '',
                tuple(c.sort_key() for c in self.conclusions))

    def __repr__(self):
        return 'Snapshot(factory=%r, work_order=%r, observed_at=%r, version=%r)' % (
            self.factory, self.work_order, self.observed_at, self.version,
        )


class ConclusionCollection(list):
    """A list of :class:`Conclusion` objects with small query helpers."""

    def by_cell(self, rowx=None, colx=None, cellname=None, sheet=None):
        found = []
        for conclusion in self:
            if sheet is not None and conclusion.sheet != sheet:
                continue
            if cellname is not None and conclusion.cellname != cellname:
                continue
            if rowx is not None and conclusion.rowx != rowx:
                continue
            if colx is not None and conclusion.colx != colx:
                continue
            found.append(conclusion)
        return ConclusionCollection(found)

    def with_status(self, status):
        return ConclusionCollection([c for c in self if c.status == status])

    def to_list(self):
        return [c.as_dict() for c in self]

    def as_dicts(self):
        return self.to_list()

    def for_factory(self, factory):
        return ConclusionCollection([c for c in self if c.factory == factory])

    def for_work_order(self, work_order, factory=None):
        if factory is None:
            return ConclusionCollection([c for c in self if c.work_order == work_order])
        return ConclusionCollection([
            c for c in self
            if c.work_order == work_order and c.factory == factory
        ])

    def find(self, **criteria):
        return self.by_cell(**criteria)

    def __getitem__(self, item):
        result = list.__getitem__(self, item)
        if isinstance(item, slice):
            return ConclusionCollection(result)
        return result


class ConflictCollection(list):
    """A list of :class:`Conflict` objects with small query helpers."""

    def with_status(self, status):
        return ConflictCollection([c for c in self if c.status == status])

    def for_factory(self, factory):
        return ConflictCollection([c for c in self if c.factory == factory])

    def for_work_order(self, work_order, factory=None):
        if factory is None:
            return ConflictCollection([c for c in self if c.work_order == work_order])
        return ConflictCollection([
            c for c in self
            if c.work_order == work_order and c.factory == factory
        ])

    def to_list(self):
        return [c.as_dict() for c in self]

    def as_dicts(self):
        return self.to_list()

    def __getitem__(self, item):
        result = list.__getitem__(self, item)
        if isinstance(item, slice):
            return ConflictCollection(result)
        return result


def _blank_cell_type(ctype):
    return ctype in (XL_CELL_EMPTY, XL_CELL_BLANK)


def resolve_cell_fill(book, sheet, rowx, colx):
    """
    Resolve the fill of one cell through the workbook's palette.

    :returns: a :class:`CellFill`.
    """
    sheet_index = sheet.number
    try:
        cell = sheet.cell(rowx, colx)
        ctype = cell.ctype
        value = cell.value
    except Exception:
        ctype, value = XL_CELL_EMPTY, u''
    xf_index = None
    if getattr(book, 'formatting_info', False):
        xf_index = sheet.cell_xf_index(rowx, colx)
        xf = book.xf_list[xf_index]
        background = xf.background
        fill_pattern = background.fill_pattern
        pattern_index = background.pattern_colour_index
        background_index = background.background_colour_index
    else:
        fill_pattern = 0
        pattern_index = None
        background_index = None
    # For a solid fill the pattern (foreground) colour is what the user sees;
    # for patterned fills the background colour is the cell background.  Keep
    # both indexes so a caller can inspect either.
    if fill_pattern:
        colour_index = pattern_index
        if colour_index is None:
            colour_index = background_index
    else:
        colour_index = None
    colour_map = getattr(book, 'colour_map', {}) or {}
    rgb = colour_map.get(colour_index) if colour_index is not None else None
    if rgb is None and fill_pattern and background_index is not None:
        # Some writers put the visible fill in the background slot.  Fall
        # back only when the foreground index has no resolvable colour.
        other = colour_map.get(background_index)
        if other is not None:
            colour_index = background_index
            rgb = other
    if isinstance(rgb, list):
        rgb = tuple(rgb)
    text = value if ctype == XL_CELL_TEXT else None
    return CellFill(
        sheet=sheet.name,
        sheet_index=sheet_index,
        rowx=rowx,
        colx=colx,
        xf_index=xf_index,
        fill_pattern=fill_pattern,
        pattern_colour_index=pattern_index,
        background_colour_index=background_index,
        colour_index=colour_index,
        palette_index=colour_index,
        rgb=rgb,
        has_text=not _blank_cell_type(ctype),
        has_note=(rowx, colx) in getattr(sheet, 'cell_note_map', {}),
        text=text,
    )


def cell_fill(book, sheet, rowx, colx):
    """Alternative public name for :func:`resolve_cell_fill`."""
    return resolve_cell_fill(book, sheet, rowx, colx)


def status_from_fill(book, sheet, rowx, colx, rules=None, rule_set=None,
                    **kwargs):
    """Interpret one cell and return just its status."""
    return inspection_conclusion(book, sheet, rowx, colx, rules=rules,
                                 rule_set=rule_set, **kwargs).status


def inspection_conclusion(book, sheet, rowx, colx, rules=None, rule_set=None,
                          factory=None, work_order=None, observed_at=None,
                          workbook_path=None, **kwargs):
    """
    Resolve one cell and interpret it against a rule table.

    This is the single-cell equivalent of :meth:`InspectionLedger.read_snapshots`;
    it is useful when a caller already knows which cells hold results.
    """
    if rule_set is None:
        if rules is None:
            raise RuleSetError('Provide either rules or a rule_set')
        rule_set = RuleSet(factory=factory, rules=rules)
    fill = resolve_cell_fill(book, sheet, rowx, colx)
    explicit = status_from_text(fill.text) if fill.has_text else None
    ledger = InspectionLedger()
    ledger.add_rule_set(rule_set)
    conclusion, conflict = ledger._make_conclusion(
        fill=fill,
        explicit_status=explicit,
        formal_pair=None,
        rule_set=rule_set,
        factory=factory,
        work_order=work_order,
        observed_at=observed_at,
        workbook_path=workbook_path,
        workbook_digest=_digest(book, book),
    )
    return conclusion


def read_cell(book, sheet, rowx, colx):
    """Return a cell's :class:`CellFill` (a shorter alias)."""
    return resolve_cell_fill(book, sheet, rowx, colx)


def conclusion_from_cell(book, sheet, rowx, colx, **kwargs):
    """Return a single :class:`Conclusion` for one cell."""
    return inspection_conclusion(book, sheet, rowx, colx, **kwargs)




def resolve_colour(book, colour_index):
    """Resolve a palette index through *book* to an RGB tuple or ``None``."""
    return (getattr(book, 'colour_map', {}) or {}).get(colour_index)


def resolve_color(book, colour_index):
    return resolve_colour(book, colour_index)


def palette_colours(book):
    """Return a copy of the book's palette index -> RGB mapping."""
    return dict(getattr(book, 'colour_map', {}) or {})


def palette_colors(book):
    return palette_colours(book)


def iter_cell_fills(book, sheet=None, include_unfilled=True):
    """
    Yield :class:`CellFill` objects for a sheet.

    All cells within ``sheet.nrows`` / ``sheet.ncols`` are visited because
    blank cells may still carry a fill that records a result.
    """
    if sheet is None:
        sheets = book.sheets()
    else:
        sheets = [sheet if hasattr(sheet, 'cell') else book.sheet_by_index(sheet)]
    for sh in sheets:
        for rowx in xrange(sh.nrows):
            for colx in xrange(sh.ncols):
                fill = resolve_cell_fill(book, sh, rowx, colx)
                if include_unfilled or fill.is_filled:
                    yield fill


def _is_path(source):
    if isinstance(source, bytes):
        return False
    if isinstance(source, EXCEL_TEXT_TYPES):
        return True
    try:
        import pathlib
    except ImportError:
        return False
    return isinstance(source, pathlib.PurePath)


def _open_book(source, **kwargs):
    """Open a path, bytes, file-like object or already-open Book."""
    if hasattr(source, 'sheet_by_index') and hasattr(source, 'xf_list'):
        return source, None
    path = None
    if _is_path(source):
        path = _text(source)
        kwargs.setdefault('formatting_info', True)
        from . import open_workbook
        return open_workbook(filename=path, **kwargs), path
    if isinstance(source, (bytes, bytearray)):
        kwargs.setdefault('formatting_info', True)
        from . import open_workbook
        return open_workbook(file_contents=source, **kwargs), path
    if hasattr(source, 'read'):
        contents = source.read()
        kwargs.setdefault('formatting_info', True)
        from . import open_workbook
        return open_workbook(file_contents=contents, **kwargs), getattr(source, 'name', None)
    kwargs.setdefault('formatting_info', True)
    from . import open_workbook
    return open_workbook(filename=source, **kwargs), path


def _digest(source, book):
    """A stable content digest for the workbook bytes, if we can get them."""
    raw = None
    if isinstance(source, bytes):
        raw = source
    elif isinstance(source, bytearray):
        raw = bytes(source)
    elif _is_path(source):
        try:
            with open(source, 'rb') as handle:
                raw = handle.read()
        except Exception:
            raw = None
    if raw is None:
        mem = getattr(book, 'mem', None)
        if isinstance(mem, bytes):
            raw = mem
        elif mem is not None:
            try:
                raw = bytes(mem)
            except Exception:
                raw = None
    if raw is None:
        return None
    return hashlib.sha256(raw).hexdigest()


class InspectionLedger(object):
    """
    A ledger of inspection conclusions read from colour-coded workbooks.

    Rule sets are registered per factory and revision.  Ingestion books are
    interpreted with the rule set that covers the work order's observation
    time, so it is safe to add a newer revision before back-filling old work
    orders.

    All queries are deterministic and independent of ingestion order.
    """

    def __init__(self, rule_sets=None, **kwargs):
        self.rule_sets = []
        self._snapshots = []
        self._receipts = {}
        self._receipt_order = []
        self._import_count = 0
        self.metadata = copy.deepcopy(kwargs.get('metadata')) if kwargs.get('metadata') else {}
        if rule_sets:
            if isinstance(rule_sets, (list, tuple)):
                for rules in rule_sets:
                    self.add_rule_set(rules)
            else:
                self.add_rule_set(rule_sets)

    # ------------------------------------------------------------------
    # Rule registration
    # ------------------------------------------------------------------
    def add_rule_set(self, rules=None, *args, **kwargs):
        """Register a :class:`RuleSet` (or the keyword arguments for one)."""
        if isinstance(rules, RuleSet):
            rule_set = rules
        elif args:
            # Positional forms: (factory, version, rules[, effective_from])
            pieces = [rules] + list(args)
            values = {}
            names = ['factory', 'version', 'rules', 'effective_from']
            for name, value in zip(names, pieces):
                values[name] = value
            values.update(kwargs)
            rule_set = RuleSet(**values)
        elif rules is not None and not kwargs:
            rule_set = RuleSet(rules=rules)
        else:
            if rules is not None:
                kwargs.setdefault('rules', rules)
            rule_set = RuleSet(**kwargs)
        existing = None
        for candidate in self.rule_sets:
            if (candidate.factory == rule_set.factory and
                    candidate.version == rule_set.version and
                    candidate.effective_from == rule_set.effective_from and
                    candidate.effective_to == rule_set.effective_to):
                existing = candidate
                break
        if existing is not None:
            self.rule_sets.remove(existing)
        self.rule_sets.append(rule_set)
        return rule_set

    register_rule_set = add_rule_set
    add_rules = add_rule_set
    register_rules = add_rule_set
    add_rule_table = add_rule_set
    define_rule_set = add_rule_set
    add_ruleset = add_rule_set
    set_rules = add_rule_set
    use_rule_set = add_rule_set
    register_rule_table = add_rule_set

    def add_rule_sets(self, *rule_sets):
        for rule_set in rule_sets:
            self.add_rule_set(rule_set)
        return self

    def rule_set_for(self, factory, observed_at=None, version=None):
        """Select the rule set that applied at ``observed_at``."""
        if isinstance(factory, RuleSet):
            return factory
        if version is None and isinstance(observed_at, RuleSet):
            return observed_at
        candidates = [rs for rs in self.rule_sets
                      if rs.factory == factory or rs.factory is None]
        if not candidates:
            raise RuleSetError(
                'No rule set for factory %r' % (factory,)
            )
        if version is not None:
            wanted = _version_key(version)
            exact = [rs for rs in candidates
                     if _version_key(rs.version) == wanted]
            if exact:
                candidates = exact
        observed_at = _as_datetime(observed_at)
        if observed_at is not None:
            covering = [rs for rs in candidates if rs.covers(observed_at)]
            if covering:
                candidates = covering
            else:
                # No rule set covers the date: use the earliest for a
                # historical order and the latest for a future order.
                candidates.sort(key=lambda rs: (
                    rs.effective_from or datetime.datetime.min,
                    rs.revision_key,
                ))
                if candidates:
                    return candidates[0] if all(
                        rs.effective_from is not None and
                        rs.effective_from > observed_at
                        for rs in candidates
                    ) else candidates[-1]
        if not candidates:
            raise RuleSetError(
                'No rule set for factory %r%s' % (
                    factory,
                    '' if observed_at is None else ' at %s' % observed_at,
                )
            )
        candidates.sort(key=lambda rs: (
            rs.effective_from or datetime.datetime.min,
            rs.revision_key,
        ))
        return candidates[-1]

    select_rule_set = rule_set_for
    resolve_rule_set = rule_set_for
    rules_for = rule_set_for

    def rule_sets_for(self, factory):
        return [rs for rs in self.rule_sets if rs.factory == factory or rs.factory is None]

    def current_rule_set(self, factory, at=None):
        return self.rule_set_for(factory, at)

    # ------------------------------------------------------------------
    # Ingestion
    # ------------------------------------------------------------------
    def ingest_workbook(self, source, factory=None, work_order=None,
                        observed_at=None, version=None, rule_set=None,
                        status_columns=None, fill_columns=None,
                        pair_by_row=True, pair_by_column=True,
                        pair_status_and_fill=None,
                        record_unknown=True, metadata=None, **kwargs):
        """
        Read a workbook and add its conclusions to the ledger.

        :param source: path, bytes, file-like object or open :class:`Book`.
        :param factory: factory name; conclusions are scoped to it.
        :param work_order: work order identifier; work orders with the same
            name at another factory are independent.
        :param observed_at: date/time at which the order was observed.  The
            rule set in force on that date is used.
        :param version: optional explicit revision label for the rule table.
        :param status_columns: optional column indexes (or names) to search
            for written statuses.
        :param fill_columns: optional column indexes to search for fills.
        :param pair_by_row: pair a written status with a fill in the same row
            when they are in different cells.
        """
        if source is None:
            source = kwargs.pop('filename', kwargs.pop('path', kwargs.pop(
                'file', kwargs.pop('source_path', None))))
        for alias in ('work_order_date', 'order_date', 'date', 'as_of',
                      'observed', 'at'):
            if observed_at is None and alias in kwargs:
                observed_at = kwargs.pop(alias)
        if factory is None:
            factory = kwargs.pop('factory_name', kwargs.pop('factory_id', None))
            if factory is None:
                factory = kwargs.pop('plant', kwargs.pop('site', UNKNOWN_FACTORY))
        if work_order is None:
            work_order = kwargs.pop('order', kwargs.pop('work_order_id', None))
            if work_order is None:
                work_order = kwargs.pop('order_id', kwargs.pop('job', None))
        if pair_status_and_fill is not None:
            pair_by_row = pair_status_and_fill
        observed_at = _as_datetime(observed_at)

        book, path = _open_book(source)
        digest = _digest(source, book)
        if work_order is None:
            work_order = self._infer_work_order(source, book, path, kwargs)
        if observed_at is None:
            observed_at = self._infer_observed_at(source, book, path, kwargs)
        selected = rule_set
        if selected is None and kwargs.get('rules') is not None:
            selected = self.add_rule_set(
                factory=factory, version=version, rules=kwargs.pop('rules'),
                effective_from=kwargs.pop('rule_set_from', None),
            )
        if selected is None:
            selected = self.rule_set_for(factory, observed_at, version)
        elif not isinstance(selected, RuleSet):
            selected = self.rule_set_for(factory, observed_at, selected)
        if selected.factory is not None and selected.factory != factory:
            raise RuleSetError(
                'Rule set %r belongs to factory %r, not %r'
                % (selected, selected.factory, factory)
            )

        conclusions, conflicts = self.read_snapshots(
            book,
            factory=factory,
            work_order=work_order,
            observed_at=observed_at,
            rule_set=selected,
            status_columns=status_columns,
            fill_columns=fill_columns,
            pair_by_row=pair_by_row,
            pair_by_column=pair_by_column,
            record_unknown=record_unknown,
            workbook_path=path or _source_name(source),
            workbook_digest=digest,
            metadata=metadata,
            **kwargs
        )
        snapshot = Snapshot(
            factory=factory,
            work_order=work_order,
            version=selected.version,
            observed_at=observed_at,
            workbook=path or _source_name(source),
            workbook_path=path,
            workbook_digest=digest,
            rule_set=selected.as_dict(),
            conclusions=conclusions,
            conflicts=conflicts,
            source=_source_name(source),
            metadata=metadata,
        )
        self._add_snapshot(snapshot)
        self._import_count += 1
        return snapshot

    ingest = ingest_workbook
    import_workbook = ingest_workbook
    load_workbook = ingest_workbook
    add_workbook = ingest_workbook
    ingest_file = ingest_workbook
    import_file = ingest_workbook
    add_file = ingest_workbook
    read_workbook = ingest_workbook
    process_workbook = ingest_workbook
    collect_workbook = ingest_workbook

    ingest_orders = ingest_workbook
    import_orders = ingest_workbook
    add_orders = ingest_workbook

    def _add_snapshot(self, snapshot):
        new_digest = _snapshot_digest(snapshot)
        for existing in self._snapshots:
            if _snapshot_digest(existing) == new_digest:
                return existing
        self._snapshots.append(snapshot)
        return snapshot

    def _infer_work_order(self, source, book, path, kwargs):
        for key in ('work_order_cell', 'order_cell'):
            cell = kwargs.get(key)
            if cell and len(cell) == 3:
                sheet = book.sheet_by_name(cell[0]) if isinstance(cell[0], str) else book.sheet_by_index(cell[0])
                return _text(sheet.cell_value(cell[1], cell[2]))
        for key in ('work_order_from_filename', 'order_from_filename'):
            if kwargs.get(key):
                name = path or _source_name(source)
                if name:
                    return os.path.splitext(os.path.basename(_text(name)))[0]
        name = path or _source_name(source)
        if name:
            return os.path.splitext(os.path.basename(_text(name)))[0]
        return UNKNOWN_WORK_ORDER

    def _infer_observed_at(self, source, book, path, kwargs):
        candidate = kwargs.get('observed_at_cell') or kwargs.get('date_cell')
        if candidate and len(candidate) == 3:
            sheet = book.sheet_by_name(candidate[0]) if isinstance(candidate[0], str) else book.sheet_by_index(candidate[0])
            return _as_datetime(sheet.cell_value(candidate[1], candidate[2]))
        return None

    # ------------------------------------------------------------------
    # Reading a workbook without adding it to a ledger
    # ------------------------------------------------------------------
    def read_snapshots(self, book, factory=None, work_order=None,
                       observed_at=None, rule_set=None, status_columns=None,
                       fill_columns=None, pair_by_row=True, pair_by_column=True,
                       record_unknown=True, workbook_path=None,
                       workbook_digest=None, metadata=None, **kwargs):
        """Interpret one open :class:`Book` and return conclusions/conflicts."""
        if _is_path(book) or isinstance(book, (bytes, bytearray)) or hasattr(book, 'read'):
            book, path = _open_book(book)
            if workbook_path is None:
                workbook_path = path
            if workbook_digest is None:
                workbook_digest = _digest(book, book)
        if not getattr(book, 'formatting_info', False):
            raise InspectionError(
                'Inspection requires open_workbook(..., formatting_info=True)'
            )
        if rule_set is None:
            if not self.rule_sets:
                raise RuleSetError('No rule set has been registered')
            rule_set = self.rule_set_for(factory, observed_at)
        if not isinstance(rule_set, RuleSet):
            rule_set = self.rule_set_for(factory, observed_at, rule_set)

        status_columns = _normalise_columns(status_columns)
        fill_columns = _normalise_columns(fill_columns)
        conclusions = ConclusionCollection()
        conflicts = ConflictCollection()

        for sheet_index in xrange(book.nsheets):
            sheet = book.sheet_by_index(sheet_index)
            status_cells = {}
            fill_cells = {}
            row_status = {}
            row_fills = {}
            for rowx in xrange(sheet.nrows):
                for colx in xrange(sheet.ncols):
                    fill = resolve_cell_fill(book, sheet, rowx, colx)
                    if status_columns is None or colx in status_columns:
                        explicit = None
                        if fill.has_text:
                            explicit = status_from_text(fill.text)
                        if explicit is not None:
                            status_cells[(rowx, colx)] = (fill, explicit)
                            row_status.setdefault(rowx, []).append(colx)
                            fill.explicit_status = explicit
                    if fill_columns is not None and colx not in fill_columns:
                        continue
                    if fill.fill_pattern and fill.rgb is not None:
                        formal_rule = rule_set.match(
                            palette_index=fill.palette_index,
                            rgb=fill.rgb,
                            text=fill.text if fill.has_text else None,
                            pattern_index=fill.pattern_colour_index,
                            background_index=fill.background_colour_index,
                        )
                        if formal_rule is not None and formal_rule.role == ROLE_FORMAL:
                            fill_cells[(rowx, colx)] = (fill, formal_rule)
                            row_fills.setdefault(rowx, []).append(colx)

            # Identify unambiguous status/fill pairs on the same row.  They
            # become one conclusion anchored at the filled cell.
            paired_status = set()
            paired_fill = {}
            if pair_by_row:
                # Pair a unique status cell and a unique fill cell on a row.
                for rowx in row_status:
                    status_cols = row_status.get(rowx, [])
                    fill_cols = row_fills.get(rowx, [])
                    if len(status_cols) == 1 and len(fill_cols) == 1:
                        status_key = (rowx, status_cols[0])
                        fill_key = (rowx, fill_cols[0])
                        if status_key != fill_key:
                            paired_status.add(status_key)
                            paired_fill[fill_key] = status_cells[status_key][1]
            if pair_by_column and status_cells and fill_cells:
                # Pair a status cell with a fill cell in the same row when
                # they were found through separate column filters.  This is
                # the common worksheet layout: status in one column, colour
                # in the next.
                status_rows = {}
                fill_rows = {}
                for key in status_cells:
                    status_rows.setdefault(key[0], []).append(key)
                for key in fill_cells:
                    fill_rows.setdefault(key[0], []).append(key)
                for rowx, status_keys in status_rows.items():
                    fill_keys = fill_rows.get(rowx, [])
                    if len(status_keys) != 1 or len(fill_keys) != 1:
                        continue
                    status_key = status_keys[0]
                    fill_key = fill_keys[0]
                    if status_key == fill_key:
                        continue
                    if status_key in fill_cells:
                        # The status cell carries its own formal fill; it is
                        # already an unambiguous reading.
                        continue
                    if status_key in paired_status:
                        continue
                    paired_status.add(status_key)
                    paired_fill[fill_key] = status_cells[status_key][1]

            # Conclusions written as status text, either alone or in a cell
            # which itself also carries a formal fill.
            for (rowx, colx), (fill, explicit) in sorted(status_cells.items()):
                if (rowx, colx) in paired_status:
                    continue
                formal_pair = fill_cells.get((rowx, colx))
                conclusion, conflict = self._make_conclusion(
                    fill=fill, explicit_status=explicit,
                    formal_pair=formal_pair,
                    rule_set=rule_set, factory=factory,
                    work_order=work_order, observed_at=observed_at,
                    workbook_path=workbook_path,
                    workbook_digest=workbook_digest, metadata=metadata,
                )
                conclusions.append(conclusion)
                if conflict is not None:
                    conflicts.append(conflict)

            # Formal fills.  Those paired with a written status in the same
            # row keep both readings; the rest stand alone.
            for (rowx, colx), (fill, formal_rule) in sorted(fill_cells.items()):
                if (rowx, colx) in status_cells:
                    continue
                explicit = paired_fill.get((rowx, colx))
                conclusion, conflict = self._make_conclusion(
                    fill=fill, explicit_status=explicit,
                    formal_pair=(fill, formal_rule),
                    rule_set=rule_set, factory=factory,
                    work_order=work_order, observed_at=observed_at,
                    workbook_path=workbook_path,
                    workbook_digest=workbook_digest, metadata=metadata,
                )
                conclusions.append(conclusion)
                if conflict is not None:
                    conflicts.append(conflict)

            # Decorative/note fills on untouched, blank cells stay unknown.
            already = set(key[:2] for key in status_cells)
            already.update(key[:2] for key in fill_cells)
            if record_unknown:
                for rowx in xrange(sheet.nrows):
                    for colx in xrange(sheet.ncols):
                        fill = resolve_cell_fill(book, sheet, rowx, colx)
                        if not fill.fill_pattern or fill.rgb is None:
                            continue
                        if (rowx, colx) in already:
                            continue
                        if fill.has_text:
                            continue
                        rule = rule_set.match(
                            palette_index=fill.palette_index,
                            rgb=fill.rgb,
                            pattern_index=fill.pattern_colour_index,
                            background_index=fill.background_colour_index,
                        )
                        if rule is not None and rule.is_decorative:
                            conclusion, conflict = self._make_conclusion(
                                fill=fill, explicit_status=None,
                                formal_pair=None, role=rule.role,
                                rule_set=rule_set, factory=factory,
                                work_order=work_order, observed_at=observed_at,
                                workbook_path=workbook_path,
                                workbook_digest=workbook_digest,
                                metadata=metadata,
                                force_unknown=True,
                            )
                            conclusions.append(conclusion)
                            if conflict is not None:
                                conflicts.append(conflict)

        conclusions.sort(key=lambda c: c.sort_key())
        conflicts.sort(key=lambda c: (
            c.factory or '', c.work_order or '', c.sheet_index if c.sheet_index is not None else -1,
            c.rowx if c.rowx is not None else -1,
            c.colx if c.colx is not None else -1,
        ))
        return conclusions, conflicts

    def _make_conclusion(self, fill, explicit_status, formal_pair,
                         rule_set, factory, work_order, observed_at,
                         workbook_path, workbook_digest, metadata=None,
                         role=None, force_unknown=False):
        formal_status = None
        rule_label = None
        rule = None
        effective_role = role
        if formal_pair is not None:
            _, rule = formal_pair
            rule_label = rule.label
            if rule.role == ROLE_FORMAL and rule.status in (PASS, FAIL):
                formal_status = rule.status
            effective_role = rule.role
        elif rule is None and fill.fill_pattern and fill.rgb is not None:
            rule = rule_set.match(
                palette_index=fill.palette_index,
                rgb=fill.rgb,
                text=fill.text if fill.has_text else None,
                pattern_index=fill.pattern_colour_index,
                background_index=fill.background_colour_index,
            )
            if rule is not None:
                rule_label = rule.label
                effective_role = rule.role
                if rule.role == ROLE_FORMAL and rule.status in (PASS, FAIL):
                    formal_status = rule.status

        conflict = False
        pending_status = None
        if explicit_status in (PASS, FAIL) and formal_status in (PASS, FAIL):
            if explicit_status != formal_status:
                status = PENDING
                conflict = True
                pending_status = PENDING
            else:
                status = explicit_status
        elif explicit_status is not None:
            status = explicit_status
        elif formal_status is not None:
            status = formal_status
        else:
            status = UNKNOWN
        if force_unknown:
            status = UNKNOWN

        if effective_role is None:
            effective_role = ROLE_DECORATIVE if status == UNKNOWN and not fill.has_text else ROLE_FORMAL
        if status == UNKNOWN and not fill.has_text and effective_role == ROLE_FORMAL:
            # An unresolved formal-looking fill on an empty cell is unknown,
            # but still has a provenance record.
            effective_role = ROLE_DECORATIVE

        conclusion = Conclusion(
            factory=factory,
            work_order=work_order,
            observed_at=observed_at,
            workbook=workbook_path,
            workbook_path=workbook_path,
            workbook_digest=workbook_digest,
            sheet=fill.sheet,
            sheet_index=fill.sheet_index,
            rowx=fill.rowx,
            colx=fill.colx,
            cellname=fill.cellname,
            xf_index=fill.xf_index,
            fill_pattern=fill.fill_pattern,
            palette_index=fill.palette_index,
            colour_index=fill.colour_index,
            pattern_colour_index=fill.pattern_colour_index,
            background_colour_index=fill.background_colour_index,
            rgb=fill.rgb,
            hex=fill.hex,
            explicit_status=explicit_status,
            formal_status=formal_status,
            pending_status=pending_status,
            status=status,
            role=effective_role,
            conflict=conflict,
            source='explicit+fill' if explicit_status and formal_status else
            ('explicit' if explicit_status else 'fill'),
            rule_label=rule_label,
            rule_set_version=rule_set.version,
            rule_set_effective_from=rule_set.effective_from,
            rule_set_effective_to=rule_set.effective_to,
            official=rule.as_dict() if rule is not None else None,
            metadata=metadata,
        )
        conflict_obj = None
        if conflict:
            conflict_obj = Conflict(
                conclusion=conclusion,
                reason='explicit status and formal fill colour disagree',
            )
        return conclusion, conflict_obj


    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------
    def snapshots(self, factory=None, work_order=None):
        """Snapshots that match the filters, in canonical (order-free) order."""
        result = []
        for snapshot in self._snapshots:
            if factory is not None and snapshot.factory != factory:
                continue
            if work_order is not None and snapshot.work_order != work_order:
                continue
            result.append(snapshot)
        result.sort(key=lambda s: s.sort_key())
        return result

    def latest_snapshot(self, factory, work_order):
        snapshots = self.snapshots(factory, work_order)
        if not snapshots:
            return None
        return snapshots[-1]

    def current_snapshot(self, factory, work_order):
        return self.latest_snapshot(factory, work_order)

    def snapshot(self, factory, work_order):
        return self.latest_snapshot(factory, work_order)

    def observations(self, factory, work_order):
        """All conclusions from the latest snapshot of a work order."""
        snapshot = self.latest_snapshot(factory, work_order)
        return ConclusionCollection(list(snapshot.conclusions)) if snapshot else ConclusionCollection()

    def snapshot_history(self, factory=None, work_order=None):
        return self.snapshots(factory, work_order)

    def latest_conclusions_for(self, factory, work_order):
        return self.latest_conclusions(factory, work_order)

    def latest_conclusion(self, factory, work_order, sheet=None,
                          rowx=None, colx=None, cellname=None):
        conclusions = self.latest_conclusions(factory, work_order)
        matches = _filter_conclusions(conclusions, sheet, rowx, colx, cellname)
        return matches[-1] if matches else None

    def latest_conclusions(self, factory=None, work_order=None,
                           sheet=None, rowx=None, colx=None, cellname=None):
        """
        Return the latest conclusion per cell, taken from the newest
        snapshot.  The result is identical regardless of ingestion order.
        """
        conclusions = ConclusionCollection()
        for snapshot in self.snapshots(factory, work_order):
            pass
        if factory is None and work_order is None:
            pairs = self._all_factory_order_pairs()
        elif factory is None:
            pairs = [(s.factory, work_order) for s in self._snapshots
                     if s.work_order == work_order]
        elif work_order is None:
            pairs = [(factory, s.work_order) for s in self._snapshots
                     if s.factory == factory]
        else:
            pairs = [(factory, work_order)]
        pairs = sorted(set((_printable(f), _printable(w)) for f, w in pairs))
        for pair_factory, pair_order in pairs:
            snaps = self.snapshots(pair_factory, pair_order)
            if not snaps:
                continue
            newest = snaps[-1]
            for conclusion in newest.conclusions:
                if _matches_filters(conclusion, sheet, rowx, colx, cellname):
                    conclusions.append(conclusion)
        conclusions.sort(key=lambda c: (
            _printable(c.factory), _printable(c.work_order),
            c.sheet_index if c.sheet_index is not None else -1,
            c.rowx if c.rowx is not None else -1,
            c.colx if c.colx is not None else -1,
        ))
        return conclusions

    latest = latest_conclusions
    conclusions = latest_conclusions
    current_conclusions = latest_conclusions
    conclusions_latest = latest_conclusions
    get_latest = latest_conclusions
    latest_results = latest_conclusions
    get_conclusions = latest_conclusions
    get_latest_conclusions = latest_conclusions
    latest_result = latest_conclusions
    results = latest_conclusions
    current_results = latest_conclusions
    resolved_conclusions = latest_conclusions

    def _all_factory_order_pairs(self):
        pairs = set()
        for snapshot in self._snapshots:
            pairs.add((_printable(snapshot.factory), _printable(snapshot.work_order)))
        return sorted(pairs)

    def conflicts(self, factory=None, work_order=None):
        """
        Return every conflict from the latest snapshot of each work order.

        Conflicts are retained beside their conclusions; a later snapshot may
        resolve a conflict, but the older snapshot's conflict is still
        available via :meth:`snapshot_conflicts`.
        """
        result = ConflictCollection()
        current = self.latest_conclusions(factory, work_order)
        for conclusion in current:
            if conclusion.conflict:
                result.append(Conflict(conclusion=conclusion))
        result.sort(key=lambda c: (
            _printable(c.factory), _printable(c.work_order),
            c.sheet_index if c.sheet_index is not None else -1,
            c.rowx if c.rowx is not None else -1,
            c.colx if c.colx is not None else -1,
        ))
        return result

    conflict_list = conflicts
    get_conflicts = conflicts
    pending = conflicts
    pending_verification = conflicts
    conflicts_latest = conflicts
    list_conflicts = conflicts
    find_conflicts = conflicts

    def snapshot_conflicts(self, factory=None, work_order=None):
        """Conflicts from every stored snapshot, for audit trails."""
        result = ConflictCollection()
        for snapshot in self.snapshots(factory, work_order):
            for conflict in snapshot.conflicts:
                result.append(conflict)
        return result

    def all_conflicts(self, factory=None, work_order=None):
        return self.snapshot_conflicts(factory, work_order)

    def conflicts_by_cell(self, factory=None, work_order=None):
        return dict(((c.sheet, c.cellname), c) for c in
                    self.conflicts(factory, work_order))

    def history(self, factory, work_order, sheet=None, rowx=None, colx=None,
                cellname=None):
        """All historical conclusions for matching cells, oldest first."""
        result = ConclusionCollection()
        for snapshot in self.snapshots(factory, work_order):
            for conclusion in snapshot.conclusions:
                if _matches_filters(conclusion, sheet, rowx, colx, cellname):
                    result.append(conclusion)
        return result

    def all_conclusions(self, factory=None, work_order=None):
        result = ConclusionCollection()
        for snapshot in self.snapshots(factory, work_order):
            result.extend(snapshot.conclusions)
        return result

    def get_conclusion(self, factory, work_order, sheet=None, rowx=None,
                       colx=None, cellname=None):
        return self.latest_conclusion(factory, work_order, sheet, rowx, colx,
                                      cellname)

    def conclusion_map(self, factory=None, work_order=None):
        """Map ``(factory, work_order, sheet, cell)`` to latest conclusion."""
        result = {}
        for conclusion in self.latest_conclusions(factory, work_order):
            key = (conclusion.factory, conclusion.work_order,
                   conclusion.sheet, conclusion.cellname)
            result[key] = conclusion
        return result

    by_cell = conclusion_map

    def status_for(self, factory, work_order, sheet=None, rowx=None, colx=None,
                   cellname=None):
        conclusion = self.latest_conclusion(factory, work_order, sheet, rowx,
                                            colx, cellname)
        return None if conclusion is None else conclusion.status

    def latest_status(self, factory, work_order, **kwargs):
        return self.status_for(factory, work_order, **kwargs)

    def summary(self, factory=None, work_order=None):
        conclusions = self.latest_conclusions(factory, work_order)
        counts = dict((status, 0) for status in STATUSES)
        for conclusion in conclusions:
            counts[conclusion.status] = counts.get(conclusion.status, 0) + 1
        return {
            'pass': counts.get(PASS, 0),
            'fail': counts.get(FAIL, 0),
            'pending': counts.get(PENDING, 0),
            'unknown': counts.get(UNKNOWN, 0),
            'total': len(conclusions),
            'conflicts': len(self.conflicts(factory, work_order)),
        }

    def export(self, factory=None, work_order=None, include_history=False,
               as_json=False, **kwargs):
        """Export conclusions (and conflicts) as plain dictionaries."""
        if include_history:
            conclusions = self.all_conclusions(factory, work_order)
        else:
            conclusions = self.latest_conclusions(factory, work_order)
        payload = {
            'factory': factory,
            'work_order': work_order,
            'conclusions': conclusions.to_list(),
            'conflicts': self.conflicts(factory, work_order).to_list(),
            'workbooks': self.workbook_list(factory, work_order),
            'summary': self.summary(factory, work_order),
        }
        if as_json or kwargs.get('json'):
            kwargs.setdefault('sort_keys', True)
            kwargs.setdefault('ensure_ascii', False)
            return json.dumps(payload, **kwargs)
        return payload

    def export_conclusions(self, factory=None, work_order=None, as_json=False, **kwargs):
        return self.export(factory, work_order, as_json=as_json, **kwargs)

    def export_conflicts(self, factory=None, work_order=None, as_json=False, **kwargs):
        payload = {'conflicts': self.conflicts(factory, work_order).to_list()}
        if as_json:
            return json.dumps(payload, sort_keys=True, ensure_ascii=False)
        return payload

    def workbook_list(self, factory=None, work_order=None):
        workbooks = []
        for snapshot in self.snapshots(factory, work_order):
            workbooks.append({
                'factory': snapshot.factory,
                'work_order': snapshot.work_order,
                'workbook': snapshot.workbook,
                'workbook_digest': snapshot.workbook_digest,
                'observed_at': snapshot.observed_at,
                'rule_set_version': snapshot.version,
                'conclusions': len(snapshot.conclusions),
                'conflicts': len(snapshot.conflicts),
            })
        sort_key = lambda w: (
            _printable(w['factory']), _printable(w['work_order']),
            w['observed_at'] or '', w['workbook_digest'] or '',
        )
        workbooks.sort(key=sort_key)
        return workbooks

    # ------------------------------------------------------------------
    # Receipts
    # ------------------------------------------------------------------
    def issue_receipt(self, factory, work_order, receipt_id=None,
                      issued_at=None, include_history=False, metadata=None):
        """
        Freeze a work order's current conclusions and return a reopenable
        :class:`Receipt`.
        """
        observations = self.latest_conclusions(factory, work_order)
        conflicts = self.conflicts(factory, work_order)
        payload = {
            'factory': factory,
            'work_order': work_order,
            'conclusions': [c.as_dict() for c in observations],
            'conflicts': [c.as_dict() for c in conflicts],
            'history': [c.as_dict() for c in self.all_conclusions(factory, work_order)]
            if include_history else [],
            'metadata': metadata,
        }
        blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        digest = hashlib.sha256(blob.encode('utf-8')).hexdigest()[:16]
        if receipt_id is None:
            ident = '%s/%s/%s' % (_printable(factory), _printable(work_order), digest)
            receipt_id = ident
        receipt = Receipt(
            receipt_id=receipt_id,
            factory=_printable(factory),
            work_order=_printable(work_order),
            issued_at=issued_at or _datetime_text(datetime.datetime.now()),
            snapshot_digest=digest,
            conclusions=observations,
            conflicts=conflicts,
            status='issued',
            version=(observations[-1].rule_set_version if observations else None),
            metadata=metadata,
        )
        self._receipts[receipt.receipt_id] = receipt
        self._receipt_order.append(receipt.receipt_id)
        return receipt

    create_receipt = issue_receipt
    make_receipt = issue_receipt
    new_receipt = issue_receipt
    issue = issue_receipt
    receipt = issue_receipt
    generate_receipt = issue_receipt
    sign_receipt = issue_receipt

    def get_receipt(self, receipt_id):
        try:
            return self._receipts[receipt_id]
        except KeyError:
            raise ReceiptError('Unknown receipt %r' % receipt_id)

    def open_receipt(self, receipt):
        """
        Reopen an existing receipt.

        Accepts a :class:`Receipt`, a receipt id, a JSON string or a dict.  The
        historical conclusions are returned even if the ledger has since seen
        newer imports.  The receipt is also registered locally by its id.
        """
        if isinstance(receipt, Receipt):
            reopened = receipt
        elif isinstance(receipt, dict):
            reopened = Receipt.from_dict(receipt)
        elif isinstance(receipt, bytes):
            reopened = Receipt.from_json(receipt.decode('utf-8'))
        elif isinstance(receipt, EXCEL_TEXT_TYPES) and not isinstance(receipt, bytes):
            if receipt.strip().startswith('{'):
                reopened = Receipt.from_json(receipt)
            else:
                reopened = self.get_receipt(receipt)
        else:
            raise ReceiptError('Cannot open receipt %r' % (receipt,))
        if reopened.receipt_id is None:
            raise ReceiptError('Receipt has no identifier')
        self._receipts[reopened.receipt_id] = reopened
        if reopened.receipt_id not in self._receipt_order:
            self._receipt_order.append(reopened.receipt_id)
        return reopened

    reopen_receipt = open_receipt
    load_receipt = open_receipt
    get_receipt_or_open = open_receipt
    read_receipt = open_receipt
    restore_receipt = open_receipt

    def receipts(self):
        return [self._receipts[ident] for ident in self._receipt_order
                if ident in self._receipts]

    def receipt_history(self, factory=None, work_order=None):
        return [r for r in self.receipts()
                if (factory is None or r.factory == factory) and
                (work_order is None or r.work_order == work_order)]

    def receipt_conclusions(self, receipt):
        return self.open_receipt(receipt).conclusions

    # ------------------------------------------------------------------
    # Serialisation
    # ------------------------------------------------------------------
    def as_dict(self):
        """Return a JSON-safe description of the ledger."""
        return {
            'rule_sets': [rule_set.as_dict() for rule_set in self.rule_sets],
            'snapshots': [
                {
                    'factory': snapshot.factory,
                    'work_order': snapshot.work_order,
                    'version': _text(snapshot.version) if snapshot.version is not None else None,
                    'observed_at': snapshot.observed_at,
                    'workbook': snapshot.workbook,
                    'workbook_digest': snapshot.workbook_digest,
                    'rule_set': snapshot.rule_set,
                    'conclusions': [c.as_dict() for c in snapshot.conclusions],
                    'conflicts': [c.as_dict() for c in snapshot.conflicts],
                    'metadata': copy.deepcopy(snapshot.metadata),
                }
                for snapshot in self._snapshots
            ],
            'receipts': [self._receipts[ident].as_dict()
                         for ident in self._receipt_order if ident in self._receipts],
        }

    to_dict = as_dict

    def to_json(self, **kwargs):
        kwargs.setdefault('sort_keys', True)
        kwargs.setdefault('ensure_ascii', False)
        return json.dumps(self.as_dict(), **kwargs)

    @classmethod
    def from_dict(cls, data, load_receipts=True):
        ledger = cls()
        for rule_set in data.get('rule_sets', []):
            ledger.add_rule_set(RuleSet.from_dict(rule_set))
        for item in data.get('snapshots', []):
            conclusions = ConclusionCollection([
                Conclusion.from_dict(c) if isinstance(c, dict) else c
                for c in item.get('conclusions', [])
            ])
            conflicts = ConflictCollection([
                Conflict.from_dict(c) if isinstance(c, dict) else c
                for c in item.get('conflicts', [])
            ])
            snapshot = Snapshot(
                factory=item.get('factory'),
                work_order=item.get('work_order'),
                version=item.get('version'),
                observed_at=item.get('observed_at'),
                workbook=item.get('workbook'),
                workbook_path=item.get('workbook'),
                workbook_digest=item.get('workbook_digest'),
                rule_set=item.get('rule_set'),
                conclusions=conclusions,
                conflicts=conflicts,
                metadata=item.get('metadata'),
            )
            ledger._add_snapshot(snapshot)
        if load_receipts:
            for receipt in data.get('receipts', []):
                reopened = Receipt.from_dict(receipt)
                ledger.open_receipt(reopened)
        return ledger

    @classmethod
    def from_json(cls, value):
        return cls.from_dict(json.loads(value))

    def save(self, path):
        with open(path, 'w') as handle:
            handle.write(self.to_json())
        return path

    @classmethod
    def load(cls, path):
        with open(path) as handle:
            return cls.from_json(handle.read())

    def save_json(self, path):
        return self.save(path)

    @classmethod
    def load_json(cls, path):
        return cls.load(path)

    def verify_receipt(self, receipt):
        """
        Check whether a receipt's frozen conclusions are still reproducible
        from the ledger's stored snapshot.
        """
        receipt = self.open_receipt(receipt)
        snapshot = self.latest_snapshot(receipt.factory, receipt.work_order)
        if snapshot is None:
            return False
        current = _snapshot_digest(snapshot)
        if current == receipt.snapshot_digest:
            return True
        current_conclusions = [c.as_dict() for c in snapshot.conclusions]
        return current_conclusions == receipt.conclusion_dicts()

    verify_receipt_state = verify_receipt

def _normalise_columns(columns):
    if columns is None:
        return None
    if isinstance(columns, int):
        return set([columns])
    if isinstance(columns, EXCEL_TEXT_TYPES) and not isinstance(columns, bytes):
        return set([_column_index(_text(columns))])
    result = set()
    for column in columns:
        if isinstance(column, int):
            result.add(column)
        elif isinstance(column, EXCEL_TEXT_TYPES) and not isinstance(column, bytes):
            result.add(_column_index(_text(column)))
        else:
            result.add(int(column))
    return result


def _column_index(name):
    name = name.strip().upper()
    if name.isdigit():
        return int(name) - 1
    index = 0
    for char in name:
        if not (u'A' <= char <= u'Z'):
            raise InspectionError('Bad column name %r' % name)
        index = index * 26 + (ord(char) - ord('A') + 1)
    return index - 1


def _source_name(source):
    if _is_path(source):
        return source
    return getattr(source, 'name', None)


def _snapshot_digest(snapshot):
    payload = {
        'factory': snapshot.factory,
        'work_order': snapshot.work_order,
        'observed_at': snapshot.observed_at,
        'version': _text(snapshot.version) if snapshot.version is not None else None,
        'workbook_digest': snapshot.workbook_digest,
        'conclusions': [c.as_dict() for c in snapshot.conclusions],
    }
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode('utf-8')).hexdigest()


def _printable(value):
    if value is None:
        return ''
    return _text(value)


def _matches_filters(conclusion, sheet=None, rowx=None, colx=None,
                     cellname=None):
    if sheet is not None and conclusion.sheet != sheet:
        return False
    if rowx is not None and conclusion.rowx != rowx:
        return False
    if colx is not None and conclusion.colx != colx:
        return False
    if cellname is not None and conclusion.cellname != cellname:
        return False
    return True


def _filter_conclusions(conclusions, sheet=None, rowx=None, colx=None,
                        cellname=None):
    return ConclusionCollection([
        c for c in conclusions
        if _matches_filters(c, sheet, rowx, colx, cellname)
    ])


def new_ledger(*args, **kwargs):
    """Create an :class:`InspectionLedger`."""
    return InspectionLedger(*args, **kwargs)


def create_ledger(*args, **kwargs):
    return InspectionLedger(*args, **kwargs)


def build_ledger(*args, **kwargs):
    return InspectionLedger(*args, **kwargs)


def open_ledger(*args, **kwargs):
    return InspectionLedger(*args, **kwargs)


def ingest_workbook(source, factory=None, work_order=None, observed_at=None,
                    rule_sets=None, ledger=None, **kwargs):
    """Ingest one workbook into a (possibly new) ledger."""
    if ledger is None:
        ledger = InspectionLedger(rule_sets or [])
    return ledger.ingest_workbook(
        source, factory=factory, work_order=work_order,
        observed_at=observed_at, **kwargs
    )


def ingest_workbooks(ledger, workbooks, factory=None, work_order=None,
                     observed_at=None, **kwargs):
    """
    Ingest an iterable of workbooks in one call.

    Each item may be a path, or a ``(source, work_order, observed_at)`` tuple.
    The ledger itself decides ordering, so the iterable's order does not
    affect the result.
    """
    snapshots = []
    for item in workbooks:
        if isinstance(item, (tuple, list)):
            source = item[0]
            order = item[1] if len(item) > 1 else work_order
            observed = item[2] if len(item) > 2 else observed_at
        else:
            source, order, observed = item, work_order, observed_at
        snapshots.append(ledger.ingest_workbook(
            source, factory=factory, work_order=order,
            observed_at=observed, **kwargs))
    return snapshots


def ledger_from_workbooks(workbooks, rule_sets=None, factory=None,
                          work_order=None, observed_at=None, **kwargs):
    """Build a ledger and ingest a list of workbooks into it."""
    ledger = InspectionLedger(rule_sets or [])
    ingest_workbooks(ledger, workbooks, factory=factory,
                     work_order=work_order, observed_at=observed_at,
                     **kwargs)
    return ledger


def read_inspection_conclusions(source, rule_sets=None, factory=None,
                                work_order=None, observed_at=None, **kwargs):
    """Read conclusions from a workbook without keeping a ledger."""
    ledger = InspectionLedger(rule_sets or [])
    book, path = _open_book(source)
    return ledger.read_snapshots(
        book, factory=factory, work_order=work_order,
        observed_at=observed_at, **kwargs
    )


read_conclusions = read_inspection_conclusions
read_cell_conclusions = read_inspection_conclusions
read_results = read_inspection_conclusions
extract_conclusions = read_inspection_conclusions

def inspection_ledger(*args, **kwargs):
    return InspectionLedger(*args, **kwargs)


def load_ledger(*args, **kwargs):
    return InspectionLedger(*args, **kwargs)


# Common alternative names for the ledger class.
Ledger = InspectionLedger
ConclusionLedger = InspectionLedger
InspectionRegistry = InspectionLedger
InspectionLog = InspectionLedger
InspectionBook = InspectionLedger
ConclusionRegister = InspectionLedger


def new_inspection_ledger(*args, **kwargs):
    return InspectionLedger(*args, **kwargs)


def create_inspection_ledger(*args, **kwargs):
    return InspectionLedger(*args, **kwargs)
