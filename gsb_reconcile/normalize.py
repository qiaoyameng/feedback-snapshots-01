import re
from datetime import datetime, timezone

_FULLWIDTH = str.maketrans("０１２３４５６７８９，．－", "0123456789,.-")

_BLANK_VALUES = {
    "", "-", "--", "—", "–", "?", "？", "n/a", "na", "null", "none",
    "未填", "待填", "空", "无", "暂无", "待补", "未补", "待核",
}

_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}


def clean_text(value):
    """Collapse vendor whitespace while keeping the cell's visible text."""
    if value is None:
        return ""
    text = str(value).replace("\xa0", " ").replace("　", " ")
    return re.sub(r"\s+", " ", text).strip()


def normalize_key(value):
    return clean_text(value).casefold()


def parse_quantity(value):
    """Return an integer quantity, or None for an empty vendor cell.

    A blank is deliberately distinct from zero. Placeholders such as 未填 and
    待核 also stay None so a supplement can fill them without silently
    becoming zero.
    """
    text = clean_text(value)
    if text.casefold() in _BLANK_VALUES:
        return None
    text = text.translate(_FULLWIDTH).replace(",", "")
    text = re.sub(r"(?i)\s*(件|个|pcs?|pieces?|qty)\s*", "", text).strip()
    match = re.search(r"[-+]?\d+", text)
    if match:
        return int(match.group(0))
    return _parse_cn_numeral(text)


def _parse_cn_numeral(text):
    if not text or any(ch not in _CN_DIGITS and ch not in _CN_UNITS for ch in text):
        return None
    total = 0
    current = 0
    for ch in text:
        if ch in _CN_DIGITS:
            current = _CN_DIGITS[ch]
        else:
            unit = _CN_UNITS[ch]
            total += (current or 1) * unit
            current = 0
    return total + current


def parse_offset(value):
    """Interpret ``+2`` / ``3`` / ``2`` as the one-based page offset."""
    if value is None or clean_text(value) == "":
        return 0
    text = clean_text(value).translate(_FULLWIDTH)
    match = re.search(r"[-+]?\d+", text)
    return int(match.group(0)) if match else 0


def parse_iso(value):
    if value is None or clean_text(value) == "":
        return None
    text = clean_text(value).replace("Z", "+00:00")
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        stamp = None
    if stamp is not None and stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc) if stamp is not None else None


def normalize_time(value):
    stamp = parse_iso(value)
    if stamp is None:
        raise ValueError("not an ISO timestamp: %r" % (value,))
    return stamp.isoformat().replace("+00:00", "Z")


def parse_record_key(value):
    """Return the record id in a display form, or '' for an empty cell."""
    text = clean_text(value)
    text = re.sub(r"[#＃]", "", text).strip()
    return text
