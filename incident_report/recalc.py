"""Independent recalculation of the workbook formulas and cached hints.

Only the formula forms used by the generated workbook are implemented:
SUM, SUMIFS, COUNTIFS, COUNTA, IF, ISNA, ABS, INT, arithmetic and sheet
references.  That is enough to verify that the saved value next to a formula
is what the formula will recalculate to.
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional, Tuple

from .verify import Cell, Sheet, read_workbook

TOKEN_RE = re.compile(
    r"""
      \s*(
        "(?:[^"]|"")*"
      | \$?[A-Za-z_一-龥][\w一-龥.]*\(
      | '(?:[^']|'')+'!\$?[A-Z]+\$?\d+(?::\$?[A-Z]+\$?\d+)?
      | \$?[A-Za-z_一-龥][\w一-龥.]*!\$?[A-Z]+\$?\d+(?::\$?[A-Z]+\$?\d+)?
      | \$?[A-Z]+\$?\d+(?::\$?[A-Z]+\$?\d+)?
      | \$?[A-Za-z_一-龥][\w一-龥.]*\$
      | \d+(?:\.\d+)?
      | [A-Za-z_一-龥][\w一-龥.]*
      | <>|>=|<=|=|<|>|&|-|\+|\*|/|\(|\)|,|:\$
      )
    """,
    re.X | re.I,
)


class Unknown(Exception):
    pass


class FormulaError(Exception):
    pass


def _tokens(formula: str) -> List[str]:
    text = formula.lstrip("=")
    result = []
    pos = 0
    while pos < len(text):
        match = TOKEN_RE.match(text, pos)
        if not match or match.end() == pos:
            if text[pos:].strip() == "":
                break
            raise Unknown(f"token at {text[pos:pos + 24]!r}")
        token = match.group(1)
        if token.strip():
            result.append(token)
        pos = match.end()
    return result


class Parser:
    def __init__(self, formula: str):
        self.tokens = _tokens(formula)
        self.index = 0

    def peek(self) -> Optional[str]:
        return self.tokens[self.index] if self.index < len(self.tokens) else None

    def take(self, expected: Optional[str] = None) -> str:
        token = self.peek()
        if token is None:
            raise FormulaError("unexpected end of formula")
        if expected is not None and token != expected:
            raise FormulaError(f"expected {expected}, got {token}")
        self.index += 1
        return token

    def parse(self):
        node = self.comparison()
        if self.peek() is not None:
            raise FormulaError(f"trailing token {self.peek()}")
        return node

    def comparison(self):
        node = self.concat()
        while self.peek() in ("=", "<", ">", "<=", ">=", "<>"):
            op = self.take()
            node = ("cmp", op, node, self.concat())
        return node

    def concat(self):
        node = self.additive()
        while self.peek() == "&":
            self.take("&")
            node = ("concat", node, self.additive())
        return node

    def additive(self):
        node = self.multiplicative()
        while self.peek() in ("+", "-"):
            op = self.take()
            node = (op, node, self.multiplicative())
        return node

    def multiplicative(self):
        node = self.unary()
        while self.peek() in ("*", "/"):
            op = self.take()
            node = (op, node, self.unary())
        return node

    def unary(self):
        if self.peek() == "-":
            self.take("-")
            return ("neg", self.unary())
        if self.peek() == "+":
            self.take("+")
            return self.unary()
        return self.primary()

    def primary(self):
        token = self.peek()
        if token is None:
            raise FormulaError("missing primary")
        if token == "(":
            self.take("(")
            node = self.comparison()
            self.take(")")
            return node
        if token.startswith('"'):
            self.take()
            return ("literal", token[1:-1].replace('""', '"'))
        if token.upper() in ("TRUE", "FALSE"):
            self.take()
            return ("literal", token.upper() == "TRUE")
        if token == "NA":
            self.take()
            self.take("(")
            self.take(")")
            return ("na",)
        if re.fullmatch(r"\d+(?:\.\d+)?", token):
            self.take()
            return ("literal", float(token))
        if token.endswith("("):
            name = self.take().rstrip("(").upper()
            args = []
            if self.peek() != ")":
                while True:
                    args.append(self.comparison())
                    if self.peek() == ",":
                        self.take(",")
                        continue
                    break
            self.take(")")
            return ("call", name, args)
        self.take()
        return ("ref", token)


def parse(formula: str):
    return Parser(formula).parse()


def _to_number(value) -> float:
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if value is None or value == "":
        return 0.0
    if isinstance(value, str):
        if value.startswith("#"):
            raise FormulaError(value)
        return float(value)
    raise FormulaError(f"not a number: {value!r}")


def _to_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        if value.upper() in ("TRUE", "FALSE"):
            return value.upper() == "TRUE"
        if value.startswith("#"):
            raise FormulaError(value)
        return bool(value)
    return bool(value)


def _col_name(col: int) -> str:
    result = ""
    while col:
        col, rem = divmod(col - 1, 26)
        result = chr(65 + rem) + result
    return result


def _split_cell(text: str) -> Tuple[int, int]:
    match = re.fullmatch(r"([A-Z]+)(\d+)", text.upper())
    if not match:
        raise Unknown(f"not a cell: {text}")
    col = 0
    for char in match.group(1):
        col = col * 26 + (ord(char) - 64)
    return int(match.group(2)), col


def _range_cells(sheet: Sheet, ref: str) -> List[Cell]:
    text = ref.replace("$", "")
    if ":" in text:
        first, last = text.split(":", 1)
    else:
        first = last = text
    row1, col1 = _split_cell(first)
    row2, col2 = _split_cell(last)
    if row1 > row2:
        row1, row2 = row2, row1
    if col1 > col2:
        col1, col2 = col2, col1
    result: List[Optional[Cell]] = []
    for row in range(row1, row2 + 1):
        for col in range(col1, col2 + 1):
            result.append(sheet.cells.get(f"{_col_name(col)}{row}"))
    return result


def _sheet_ref(token: str, sheets: Dict[str, Sheet]) -> Tuple[Optional[Sheet], str]:
    if "!" in token:
        name, cell = token.rsplit("!", 1)
        name = name.strip("'").replace("''", "'")
        if name not in sheets:
            raise Unknown(f"unknown sheet in {token}")
        return sheets[name], cell
    return None, token


def cell_value(cell: Optional[Cell]) -> Any:
    if cell is None or cell.value is None:
        return None
    if cell.type == "e":
        raise FormulaError(str(cell.value))
    if cell.type == "b":
        return cell.value == "1"
    try:
        return float(cell.value)
    except ValueError:
        return cell.value


def evaluate(node, sheets: Dict[str, Sheet], current: Sheet) -> Any:
    kind = node[0]
    if kind == "literal":
        return node[1]
    if kind == "na":
        raise FormulaError("#N/A")
    if kind == "ref":
        target, cell_ref = _sheet_ref(node[1], sheets)
        return cell_value((target or current).cells.get(cell_ref.replace("$", "")))
    if kind == "neg":
        return -_to_number(evaluate(node[1], sheets, current))
    if kind in ("+", "-", "*", "/"):
        left = _to_number(evaluate(node[1], sheets, current))
        right = _to_number(evaluate(node[2], sheets, current))
        if kind == "+":
            return left + right
        if kind == "-":
            return left - right
        if kind == "*":
            return left * right
        if right == 0:
            raise FormulaError("#DIV/0!")
        return left / right
    if kind == "concat":
        return f"{evaluate(node[1], sheets, current)}{evaluate(node[2], sheets, current)}"
    if kind == "cmp":
        left = evaluate(node[2], sheets, current)
        right = evaluate(node[3], sheets, current)
        if not (isinstance(left, (int, float)) and isinstance(right, (int, float))):
            left = "" if left is None else str(left)
            right = "" if right is None else str(right)
        op = node[1]
        if op == "=":
            return left == right
        if op == "<":
            return left < right
        if op == ">":
            return left > right
        if op == "<=":
            return left <= right
        if op == ">=":
            return left >= right
        if op == "<>":
            return left != right
    if kind == "call":
        name = node[1]
        args = node[2]
        if name == "IF":
            condition = _to_bool(evaluate(args[0], sheets, current))
            branch = args[1] if condition else args[2]
            return evaluate(branch, sheets, current)
        if name == "OR":
            return any(_to_bool(evaluate(arg, sheets, current)) for arg in args)
        if name == "AND":
            return all(_to_bool(evaluate(arg, sheets, current)) for arg in args)
        if name == "ISNA":
            try:
                value = evaluate(args[0], sheets, current)
            except FormulaError as error:
                if str(error) in ("#N/A", "#NUM!"):
                    return True
                raise
            return value == "#N/A"
        if name == "ABS":
            return abs(_to_number(evaluate(args[0], sheets, current)))
        if name == "INT":
            return float(math.floor(_to_number(evaluate(args[0], sheets, current))))
        if name == "NA":
            raise FormulaError("#N/A")
        if name == "SUM":
            total = 0.0
            for arg in args:
                if arg[0] == "ref":
                    target, ref = _sheet_ref(arg[1], sheets)
                    target_sheet = target or current
                    for cell in _range_cells(target_sheet, ref):
                        if cell is None:
                            continue
                        if cell.formula:
                            total += _to_number(
                                evaluate(parse(cell.formula), sheets, target_sheet)
                            )
                        else:
                            value = cell_value(cell)
                            if isinstance(value, str) and not value.startswith("#"):
                                continue
                            total += _to_number(value)
                else:
                    total += _to_number(evaluate(arg, sheets, current))
            return total
        if name in ("SUMIFS", "COUNTIFS"):
            return _criteria(name, args, sheets, current)
        if name == "COUNTA":
            total = 0
            for arg in args:
                if arg[0] != "ref":
                    raise Unknown("COUNTA non-reference")
                target, ref = _sheet_ref(arg[1], sheets)
                cells = _range_cells(target or current, ref)
                total += sum(1 for cell in cells if cell_value(cell) not in (None, ""))
            return float(total)
    raise Unknown(f"unsupported node {kind}")


def _criteria(name: str, args, sheets: Dict[str, Sheet], current: Sheet) -> float:
    if name == "SUMIFS":
        target_node = args[0]
        ranges = args[1:]
        target, target_ref = _sheet_ref(target_node[1], sheets)
        target_cells = _range_cells(target or current, target_ref)
    else:
        target_node = None
        ranges = args
        target_cells = []
    pairs = []
    for index in range(0, len(ranges), 2):
        condition_node, criterion_node = ranges[index], ranges[index + 1]
        cond_sheet, cond_ref = _sheet_ref(condition_node[1], sheets)
        pairs.append((_range_cells(cond_sheet or current, cond_ref), criterion_node))
    length = len(target_cells) if target_cells else len(pairs[0][0])
    total = 0.0
    count = 0
    for index in range(length):
        if not all(index < len(cells) for cells, _ in pairs):
            continue
        if all(
            cells[index] is not None
            and _matches(
                cell_value(cells[index]), evaluate(criterion, sheets, current)
            )
            for cells, criterion in pairs
        ):
            count += 1
            if target_cells:
                total += _to_number(cell_value(target_cells[index]))
    return total if name == "SUMIFS" else float(count)


def _matches(value, criterion) -> bool:
    if isinstance(criterion, str) and criterion.startswith((">", "<", "=", "!")):
        op = "="
        rest = criterion
        for prefix in (">=", "<=", "<>", ">", "<", "=", "!"):
            if criterion.startswith(prefix):
                op = "<>" if prefix == "!" else prefix
                rest = criterion[len(prefix):]
                break
        try:
            criterion_value = float(rest)
            left = _to_number(value)
        except (ValueError, FormulaError):
            left = "" if value is None else str(value)
            criterion_value = rest
        if op == ">":
            return left > criterion_value
        if op == "<":
            return left < criterion_value
        if op == ">=":
            return left >= criterion_value
        if op == "<=":
            return left <= criterion_value
        if op == "=":
            return left == criterion_value
        return left != criterion_value
    if isinstance(criterion, float) and isinstance(value, str) and value.startswith("#"):
        return False
    if isinstance(criterion, float) and isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return False
    return value == criterion


def recalculate(path: str) -> Dict[str, Dict[str, Any]]:
    """Return every formula cell keyed by sheet, with its recalculation."""
    archive, sheets, _ = read_workbook(path)
    results = {}
    for name, sheet in sheets.items():
        for ref, cell in sheet.cells.items():
            if not cell.formula:
                continue
            try:
                value = evaluate(parse(cell.formula), sheets, sheet)
                results.setdefault(name, {})[ref] = value
            except Unknown:
                results.setdefault(name, {})[ref] = "UNKNOWN"
            except FormulaError as error:
                results.setdefault(name, {})[ref] = str(error)
    return results
