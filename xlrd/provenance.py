# Copyright (c) 2005-2013 Stephen John Machin, Lingfo Pty Ltd
# This module is part of the xlrd package, which is released under a
# BSD-style licence.

"""
Cell provenance, decimal posting and ticket balancing.

Cells that display identically may come from physically different BIFF
records: a compressed fixed-point :class:`RK` value, an IEEE 754 double in a
``NUMBER`` record, a member of a ``MULRK`` record or the cached result of a
``FORMULA`` record.  This module keeps the physical origin of every posted
amount separate from its displayed value, rounds to warehouse cents using the
banker's (half-to-even) rule, and solves the signed-net constraint of a whole
ticket while only touching explicitly approved physical cells.
"""

from decimal import Decimal, ROUND_HALF_EVEN, localcontext

from .biffh import (
    XL_BLANK, XL_BOOLERR, XL_BOOLERR_B2, XL_FORMULA, XL_FORMULA3, XL_FORMULA4,
    XL_INTEGER, XL_LABEL, XL_LABELSST, XL_MULBLANK, XL_MULRK, XL_NUMBER,
    XL_NUMBER_B2, XL_RK, XL_RSTRING,
)

#: Round every posting to two decimal places (one cent).
CENT = Decimal('0.01')

#: Banker's rounding (round half to even) at the cent boundary.
ROUNDING_RULE = 'bankers_half_even_2dp'

# Physical BIFF record names, keyed by record code.
CELL_RECORD_NAMES = {
    0: 'NO_RECORD_EMPTY',
    XL_NUMBER: 'NUMBER',
    XL_NUMBER_B2: 'NUMBER_B2',
    XL_RK: 'RK',
    XL_MULRK: 'MULRK',
    XL_FORMULA: 'FORMULA',
    XL_FORMULA3: 'FORMULA',
    XL_FORMULA4: 'FORMULA',
    XL_INTEGER: 'INTEGER',
    XL_BOOLERR: 'BOOLERR',
    XL_BOOLERR_B2: 'BOOLERR_B2',
    XL_BLANK: 'BLANK',
    XL_MULBLANK: 'MULBLANK',
    XL_LABELSST: 'LABELSST',
    XL_LABEL: 'LABEL',
    XL_RSTRING: 'RSTRING',
}

#: How the value bytes are physically stored.
STORAGE_IEEE754_DOUBLE = 'ieee754_double'
STORAGE_RK_SCALED_INTEGER = 'rk_scaled_integer'
STORAGE_RK_INTEGER = 'rk_integer'
STORAGE_RK_FLOAT_FRAGMENT = 'rk_ieee754_float_fragment'
STORAGE_RK_SCALED_FLOAT_FRAGMENT = 'rk_scaled_ieee754_float_fragment'
STORAGE_INTEGER16 = 'integer16'
STORAGE_BOOL = 'bool'
STORAGE_ERROR = 'error'
STORAGE_TEXT = 'text'
STORAGE_BLANK = 'blank'
STORAGE_EMPTY = 'empty_without_record'

#: How the exposed Python value was derived from the physical bytes.
DISPLAY_NUMBER_DOUBLE = 'number_record_ieee754_double'
DISPLAY_RK = 'rk_record_decoded'
DISPLAY_MULRK = 'mulrk_member_decoded'
DISPLAY_FORMULA_CACHE = 'formula_cached_result'
DISPLAY_INTEGER_PROMOTED = 'integer_record_promoted_to_float'
DISPLAY_BOOLERR = 'boolerr_record'
DISPLAY_BLANK = 'blank_record'
DISPLAY_EMPTY_PADDING = 'empty_padding_without_record'
DISPLAY_TEXT = 'text_record'

_RK_STORAGE_BY_FLAGS = {
    0: STORAGE_RK_FLOAT_FRAGMENT,
    1: STORAGE_RK_SCALED_FLOAT_FRAGMENT,
    2: STORAGE_RK_INTEGER,
    3: STORAGE_RK_SCALED_INTEGER,
}


def rk_storage_kind(encoding_flags):
    """Return the physical storage kind of a 4-byte RK encoding."""
    return _RK_STORAGE_BY_FLAGS[encoding_flags & 0x03]


def bankers_round_2(value):
    """
    Round a numeric cell value to warehouse cents (two decimal places) using
    the banker's half-to-even rule of the transaction table.

    The exact binary quantity of the float is used, so a value that merely
    prints like a half cent is not treated as an exact tie.

    :rtype: :class:`decimal.Decimal`
    """
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_EVEN)


def is_exact_half_cent(value):
    """
    ``True`` when the exact stored quantity sits precisely on a half-cent
    boundary (its third decimal digit is exactly 5 and nothing follows).
    """
    scaled = Decimal(value) * 1000
    integral = scaled.to_integral_value()
    if scaled != integral:
        return False
    return int(integral) % 10 == 5


class CellProvenance(object):
    """
    The physical origin and display derivation of one cell.

    The amount exposed by :meth:`xlrd.sheet.Sheet.cell_value` is never
    modified: provenance only records where the bytes live, how they decode,
    and how a cent-accurate posting value is derived from them.
    """

    __slots__ = (
        'rowx', 'colx', 'ctype', 'xf_index', 'value',
        'record_code', 'record_name', 'record_offset',
        'member_index', 'member_offset',
        'storage', 'encoding_flags', 'raw', 'display_source',
        'booked', 'half_cent', 'rounding_rule', 'verified',
    )

    def __init__(self, rowx, colx, ctype, xf_index, value,
                 record_code, record_offset, storage, display_source,
                 raw=b'', member_index=None, member_offset=None,
                 encoding_flags=None, booked=None, half_cent=False,
                 verified=True):
        self.rowx = rowx
        self.colx = colx
        self.ctype = ctype
        self.xf_index = xf_index
        self.value = value
        self.record_code = record_code
        self.record_name = CELL_RECORD_NAMES.get(record_code, 'UNKNOWN')
        #: Offset of the physical record header in the workbook stream.
        self.record_offset = record_offset
        #: For MULRK/MULBLANK members, the zero-based member index.
        self.member_index = member_index
        #: Stream offset of the member's own value bytes.
        self.member_offset = member_offset
        self.storage = storage
        self.encoding_flags = encoding_flags
        #: The exact value-bearing bytes of the cell.
        self.raw = raw
        self.display_source = display_source
        #: Banker's-rounded cent posting, or ``None`` when not numeric.
        self.booked = booked
        self.half_cent = half_cent
        self.rounding_rule = ROUNDING_RULE if booked is not None else None
        #: ``False`` for blank/empty padding that cannot confirm a value.
        self.verified = verified

    def location(self):
        """Human-readable physical location of the cell, including member."""
        text = 'R%dC%d %s@%d' % (
            self.rowx + 1, self.colx + 1, self.record_name, self.record_offset)
        if self.member_index is not None:
            text += '#%d' % self.member_index
        return text


def decode_raw_value(provenance):
    """
    Re-decode the original quantity straight from the retained physical bytes.

    This is the reversal path: a posting may change the displayed/booked
    layer, but the amount and its tail difference can always return to their
    own original bytes.
    """
    storage = provenance.storage
    raw = provenance.raw
    if storage in (
        STORAGE_IEEE754_DOUBLE,
    ):
        from struct import unpack
        return unpack('<d', raw)[0]
    if storage in (
        STORAGE_RK_SCALED_INTEGER,
        STORAGE_RK_INTEGER,
        STORAGE_RK_FLOAT_FRAGMENT,
        STORAGE_RK_SCALED_FLOAT_FRAGMENT,
    ):
        from .sheet import unpack_RK
        return unpack_RK(raw)
    if storage == STORAGE_INTEGER16:
        from struct import unpack
        return float(unpack('<H', raw)[0])
    if storage == STORAGE_BOOL or storage == STORAGE_ERROR:
        return raw[0] if raw else 0
    if storage == STORAGE_TEXT:
        return provenance.value
    return provenance.value


class AdjustmentRule(object):
    """
    Whether one ticket row is allowed to take a cent make-up on its real
    physical cell, and the maximum move in cents.
    """

    __slots__ = ('rowx', 'allowed', 'max_delta_cents', 'note')

    def __init__(self, rowx, allowed=True, max_delta_cents=1, note=''):
        self.rowx = rowx
        self.allowed = allowed
        self.max_delta_cents = max_delta_cents
        self.note = note


class PostedLine(object):
    """One auditable row: original value, its rule, and the final posting."""

    __slots__ = (
        'rowx', 'colx', 'provenance', 'original_value', 'original_decimal',
        'base_booked', 'half_cent', 'booked', 'delta_cents', 'rule',
        'adjustment_used', 'verified', 'cost',
    )

    def __init__(self, provenance, rule):
        self.provenance = provenance
        self.rowx = provenance.rowx
        self.colx = provenance.colx
        self.original_value = provenance.value
        self.original_decimal = (
            Decimal(provenance.value) if provenance.booked is not None
            else None)
        self.base_booked = provenance.booked
        self.half_cent = provenance.half_cent
        self.rule = rule
        self.verified = provenance.verified
        self.booked = self.base_booked
        self.delta_cents = 0
        self.adjustment_used = False
        self.cost = 0

    def journal_entry(self):
        """All facts about the row, cross-checkable against each other."""
        return {
            'rowx': self.rowx,
            'colx': self.colx,
            'location': self.provenance.location(),
            'record_name': self.provenance.record_name,
            'storage': self.provenance.storage,
            'display_source': self.provenance.display_source,
            'raw': bytes(self.provenance.raw),
            'original_value': self.original_value,
            'original_decimal': (
                str(self.original_decimal)
                if self.original_decimal is not None else None),
            'half_cent': self.half_cent,
            'base_booked': str(self.base_booked) if self.base_booked is not None else None,
            'rule_allows_adjustment': bool(self.rule and self.rule.allowed),
            'delta_cents': self.delta_cents,
            'booked': str(self.booked) if self.booked is not None else None,
            'cost': self.cost,
            'verified': self.verified,
        }

    def snapshot(self):
        """Independent copy so historical postings are not mutated later."""
        snap = PostedLine.__new__(PostedLine)
        for attr in self.__slots__:
            setattr(snap, attr, getattr(self, attr))
        return snap


class TicketConflictError(ValueError):
    """Raised when individually valid rows cannot balance as one ticket."""

    def __init__(self, ticket_name, residual_cents, adjustable_count):
        self.ticket_name = ticket_name
        self.residual_cents = residual_cents
        self.adjustable_count = adjustable_count
        msg = (
            "Ticket %r has no feasible posting: signed-net residual is "
            "%+d cent(s) but only %d approved physical cell(s) may be "
            "adjusted by one cent each."
            % (ticket_name, residual_cents, adjustable_count)
        )
        super(TicketConflictError, self).__init__(msg)


class PostingResult(object):
    """An immutable snapshot of one effective posting of a ticket."""

    __slots__ = (
        'sequence', 'ticket_name', 'signed_net', 'lines',
        'total_booked', 'total_cost', 'feasible', 'conflict',
    )

    def __init__(self, sequence, ticket_name, signed_net, lines,
                 feasible, conflict=None):
        self.sequence = sequence
        self.ticket_name = ticket_name
        self.signed_net = signed_net
        self.lines = lines
        self.feasible = feasible
        self.conflict = conflict
        if feasible:
            self.total_booked = sum(
                (line.booked for line in lines
                 if line.verified and line.booked is not None),
                Decimal('0'),
            )
            self.total_cost = sum(line.cost for line in lines)
        else:
            self.total_booked = None
            self.total_cost = None

    def journal(self):
        """Per-row audit trail for this historical posting."""
        return [line.journal_entry() for line in self.lines]


class Ticket(object):
    """
    The signed net amount of one ticket constrains every row posting.

    Each row starts from its own banker's-rounded original bytes.  A cent
    make-up may only land on a verified physical cell whose row carries an
    approving :class:`AdjustmentRule`.  The feasible posting with the minimum
    total adjustment cost is selected; if rows are individually postable but
    the group total has no solution, the conflicting ticket is named.
    """

    def __init__(self, sheet, signed_net, amount_colx=None, rows=None,
                 rules=None, name=None):
        self.sheet = sheet
        self.name = name or getattr(sheet, 'name', 'ticket')
        with localcontext() as context:
            context.prec = 50
            self.signed_net = Decimal(signed_net).quantize(CENT)
        self.amount_colx = amount_colx
        self.rules = dict(rules or {})
        self.history = []
        self.lines = self._build_lines(rows)

    def _build_lines(self, rows):
        provenance_map = getattr(self.sheet, 'provenance_map', None)
        if not provenance_map:
            raise ValueError(
                "Sheet %r has no provenance data; open the workbook with "
                "provenance=True." % self.name)
        if rows is None:
            rows = sorted(set(key[0] for key in provenance_map))
        lines = []
        for rowx in rows:
            if self.amount_colx is not None:
                key = (rowx, self.amount_colx)
                candidates = [key] if key in provenance_map else []
            else:
                candidates = sorted(
                    key for key in provenance_map if key[0] == rowx)
            for key in candidates:
                provenance = provenance_map[key]
                rule = self.rules.get(rowx)
                if rule is not None and (
                        not provenance.verified or provenance.booked is None):
                    raise ValueError(
                        "Adjustment rule on row %d targets %s, which is not "
                        "a verified numeric physical cell."
                        % (rowx, provenance.location()))
                if provenance.booked is None:
                    # Blank/empty/text cells: kept visible but never invented
                    # or copied from a neighbouring compressed cell.
                    lines.append(PostedLine(provenance, rule))
                    continue
                if rule is not None and rule.rowx != rowx:
                    raise ValueError("Adjustment rule row does not match.")
                lines.append(PostedLine(provenance, rule))
        return lines

    def _numeric_lines(self):
        # Only confirmed numeric cells carry a cent posting; text and blank
        # cells are retained for audit but never enter the money balance.
        return [line for line in self.lines
                if line.verified and line.base_booked is not None]

    def _adjustable_lines(self):
        return [
            line for line in self._numeric_lines()
            if line.rule is not None and line.rule.allowed
            and line.rule.max_delta_cents >= 1
        ]

    def residual_cents(self):
        """Signed net minus the sum of unadjusted banker's postings."""
        total = sum(
            (line.base_booked for line in self._numeric_lines()),
            Decimal('0'),
        )
        residual = self.signed_net - total
        cents = (residual * 100).to_integral_value()
        if cents != residual * 100:
            raise ValueError(
                "Signed net and row postings are not on a whole-cent grid.")
        return int(cents)

    def can_balance(self):
        """``True`` when approved cells can absorb the whole residual."""
        residual = self.residual_cents()
        return abs(residual) <= len(self._adjustable_lines())

    def conflict(self):
        """A human-readable conflict description, or ``None``."""
        if self.can_balance():
            return None
        return (
            "ticket=%r residual_cents=%+d adjustable_physical_cells=%d"
            % (self.name, self.residual_cents(),
               len(self._adjustable_lines()))
        )

    def solve(self):
        """
        Produce the minimum-cost effective posting and append it to
        :attr:`history`.

        :raises TicketConflictError: when the group total cannot be matched.
        """
        residual = self.residual_cents()
        adjustable = self._adjustable_lines()
        if abs(residual) > len(adjustable):
            error = TicketConflictError(
                self.name, residual, len(adjustable))
            result = PostingResult(
                len(self.history) + 1, self.name, self.signed_net,
                [line.snapshot() for line in self.lines],
                feasible=False, conflict=str(error))
            self.history.append(result)
            raise error

        sign = 1 if residual > 0 else -1
        chosen = set()
        for line in adjustable[:abs(residual)]:
            chosen.add(id(line))
        for line in self.lines:
            line.booked = line.base_booked
            line.delta_cents = 0
            line.adjustment_used = False
            line.cost = 0
            if line.verified and id(line) in chosen:
                line.delta_cents = sign
                line.booked = line.base_booked + Decimal(sign) * CENT
                line.adjustment_used = True
                line.cost = abs(line.delta_cents)

        result = PostingResult(
            len(self.history) + 1, self.name, self.signed_net,
            [line.snapshot() for line in self.lines], feasible=True)
        if result.total_booked != self.signed_net:
            raise AssertionError("Internal posting balance failure.")
        self.history.append(result)
        return result

    def revert(self):
        """
        Record a new posting in which every make-up is reversed; all rows
        return to their own banker's-rounded original bytes.
        """
        for line in self.lines:
            line.booked = line.base_booked
            line.delta_cents = 0
            line.adjustment_used = False
            line.cost = 0
        result = PostingResult(
            len(self.history) + 1, self.name, self.signed_net,
            [line.snapshot() for line in self.lines], feasible=True)
        self.history.append(result)
        return result

    def journal(self):
        """Original value, reversal rule and final booking for every row."""
        return [line.journal_entry() for line in self.lines]
