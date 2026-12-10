"""Page scanning, response classification, and signed-part validation."""

from __future__ import absolute_import, division, unicode_literals

import hashlib
import hmac
import re

from dataclasses import dataclass, field
from typing import List, Optional, Tuple
import html5lib
from html5lib.constants import E as ERROR_MESSAGES


# ---------------------------------------------------------------------------
# Response kinds
# ---------------------------------------------------------------------------

HTTP_ERROR = "http_error"
PLACEHOLDER = "placeholder"
PART = "part"
UNRECOGNIZED = "unrecognized"

# Book states.  "pending_fetch" and "pending_verification" are deliberately
# distinct: the first is retryable transport/timing work, the second requires
# source-side evidence.
PENDING_FETCH = "pending_fetch"
PENDING_VERIFICATION = "pending_verification"
CONFIRMED = "confirmed"

FIXTURE_SIGNING_KEY = b"fixture-signing-key-v1"


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def local_name(tag):
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        tag = tag.rsplit("}", 1)[-1]
    return tag.lower()


def _element_text(element):
    return "".join(element.itertext()).strip()


def _parse_tree(body):
    parser = html5lib.HTMLParser(
        tree=html5lib.getTreeBuilder("etree"),
        namespaceHTMLElements=False,
        strict=False,
    )
    document = parser.parse(body)
    return parser, document


def _warning_dict(position, code, datavars):
    template = ERROR_MESSAGES.get(code, 'Unknown error "%s"' % code)
    try:
        message = template % (datavars or {})
    except (KeyError, TypeError, ValueError):
        message = template
    line, column = position
    return {
        "code": code,
        "position": {"line": line, "column": column},
        "datavars": dict(datavars or {}),
        "message": message,
    }


# ---------------------------------------------------------------------------
# Page scan
# ---------------------------------------------------------------------------

@dataclass
class Link:
    href: str
    book: Optional[str]
    text: str
    registered: bool

    def to_dict(self):
        return {
            "href": self.href,
            "book": self.book,
            "text": self.text,
            "registered": self.registered,
        }


@dataclass
class PageScan:
    warnings: List[dict] = field(default_factory=list)
    registered_links: List[Link] = field(default_factory=list)
    unregistered_links: List[Link] = field(default_factory=list)
    title: str = ""

    def to_dict(self):
        return {
            "warnings": self.warnings,
            "registered_links": [link.to_dict() for link in self.registered_links],
            "unregistered_links": [link.to_dict() for link in self.unregistered_links],
            "title": self.title,
        }

    @property
    def warning_codes(self):
        return [warning["code"] for warning in self.warnings]


def scan_page(body):
    """Return warnings and links, independently of whether parsing succeeded.

    html5lib recovers from the table-anchor foster-parenting error.  The
    warning must be recorded, but ``registered_links`` is still populated: a
    warning is not a collection failure.
    """
    parser, document = _parse_tree(body)
    scan = PageScan(warnings=[_warning_dict(*error) for error in parser.errors])

    for element in document.iter():
        if local_name(element.tag) == "title":
            scan.title = _element_text(element)

    for element in document.iter():
        if local_name(element.tag) != "a":
            continue
        href = element.get("href")
        if not href:
            continue
        book = element.get("data-book")
        book = book.strip() if isinstance(book, str) else None
        link = Link(
            href=href.strip(),
            book=book or None,
            text=_element_text(element),
            registered=bool(book),
        )
        if link.registered:
            scan.registered_links.append(link)
        else:
            scan.unregistered_links.append(link)
    return scan


# ---------------------------------------------------------------------------
# Signed parts
# ---------------------------------------------------------------------------

@dataclass
class ItemRecord:
    item_id: str
    signature: Optional[str]
    signature_valid: bool
    payload: str

    def to_dict(self):
        return {
            "item_id": self.item_id,
            "signature": self.signature,
            "signature_valid": self.signature_valid,
            "payload": self.payload,
        }


@dataclass
class BookPart:
    book: str
    page: Optional[int]
    total: Optional[int]
    items: List[ItemRecord]
    manifest_signature: Optional[str]
    manifest_signature_valid: Optional[bool]
    position: int

    @property
    def item_count(self):
        return len(self.items)

    def to_dict(self):
        return {
            "book": self.book,
            "page": self.page,
            "total": self.total,
            "item_count": self.item_count,
            "manifest_signature": self.manifest_signature,
            "manifest_signature_valid": self.manifest_signature_valid,
            "items": [item.to_dict() for item in self.items],
        }


@dataclass
class PartParse:
    warnings: List[dict]
    parts: List[BookPart]
    title: str

    @property
    def declared_books(self):
        return tuple(part.book for part in self.parts)

    def to_dict(self):
        return {
            "warnings": self.warnings,
            "title": self.title,
            "declared_books": list(self.declared_books),
            "parts": [part.to_dict() for part in self.parts],
        }

    def part_for(self, book):
        matches = [part for part in self.parts if part.book == book]
        if len(matches) == 1:
            return matches[0]
        return None


def _item_canonical(book, page, item_id):
    return "%s|%s|%s" % (book, page, item_id)


def _manifest_canonical(book, page, total, item_ids):
    return "%s|%s|%s|%s" % (book, page, total, ",".join(item_ids))


def verify_signature(message, signature, key):
    if not signature:
        return False
    key = key or FIXTURE_SIGNING_KEY
    expected = hmac.new(
        key, message.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


def _parse_int(value):
    if value is None:
        return None
    try:
        return int(value.strip())
    except (AttributeError, ValueError):
        return None


def parse_part(body, signing_key=FIXTURE_SIGNING_KEY):
    """Parse zero or more book declarations from a response body."""
    parser, document = _parse_tree(body)
    warnings = [_warning_dict(*error) for error in parser.errors]
    title = ""
    parts = []

    for position, element in enumerate(document.iter()):
        if local_name(element.tag) == "title":
            title = _element_text(element)
        if local_name(element.tag) != "section":
            continue
        book = element.get("data-book")
        if not book:
            continue
        book = book.strip()
        page = _parse_int(element.get("data-page"))
        total = _parse_int(element.get("data-total"))
        manifest_signature = element.get("data-signature")
        items = []

        for child in element.iter():
            if child is element or local_name(child.tag) != "item":
                continue
            item_id = child.get("data-id")
            if item_id is None:
                item_id = ""
            item_id = item_id.strip()
            signature = child.get("data-signature")
            payload = _element_text(child)
            if total and total > 0:
                valid = verify_signature(
                    _item_canonical(book, page, item_id), signature, signing_key
                )
            else:
                # A legitimate empty part has no items to sign.  Present but
                # bogus signatures on empty parts are still checked below.
                valid = verify_signature(
                    _item_canonical(book, page, item_id), signature, signing_key
                ) if signature else True
            items.append(ItemRecord(item_id, signature, valid, payload))

        manifest_valid = None
        if manifest_signature:
            manifest_valid = verify_signature(
                _manifest_canonical(
                    book, page, total, [item.item_id for item in items]
                ),
                manifest_signature,
                signing_key,
            )
        parts.append(
            BookPart(
                book=book,
                page=page,
                total=total,
                items=items,
                manifest_signature=manifest_signature,
                manifest_signature_valid=manifest_valid,
                position=position,
            )
        )

    return PartParse(warnings=warnings, parts=parts, title=title)


def is_placeholder(body, parsed=None):
    parsed = parsed or parse_part(body)
    if parsed.parts:
        return False
    normalized_title = re.sub(r"\s+", "", parsed.title)
    return normalized_title == "制单中"


@dataclass
class Classification:
    kind: str
    reason: str
    parsed: PartParse
    declared_books: Tuple[str, ...] = ()

    def to_dict(self):
        return {
            "kind": self.kind,
            "reason": self.reason,
            "declared_books": list(self.declared_books),
            "title": self.parsed.title,
            "warnings": self.parsed.warnings,
            "parts": [part.to_dict() for part in self.parsed.parts],
        }


def classify_response(status, body, signing_key=FIXTURE_SIGNING_KEY):
    """Classify one response without conflating HTTP status with validity."""
    parsed = parse_part(body, signing_key)
    if status != 200:
        return Classification(HTTP_ERROR, "HTTP status %s" % status, parsed)
    if parsed.parts:
        return Classification(
            PART,
            "valid part document declaring %s" % (", ".join(parsed.declared_books),),
            parsed,
            tuple(parsed.declared_books),
        )
    if is_placeholder(body, parsed):
        return Classification(
            PLACEHOLDER,
            'HTTP 200 placeholder body ("制单中"); not a part',
            parsed,
        )
    return Classification(
        UNRECOGNIZED,
        "HTTP 200 body declares no part and is not the known placeholder",
        parsed,
    )


def validation_for(part, expected_page, signing_key=FIXTURE_SIGNING_KEY):
    """Validate a declared part against the ledger's expected page."""
    problems = []
    if part.page != expected_page:
        problems.append(
            "page mismatch: declared %r, expected %r" % (part.page, expected_page)
        )
    if part.total is None or part.total < 0:
        problems.append("missing or invalid data-total")
    elif part.total != part.item_count:
        problems.append(
            "count mismatch: data-total=%s, items=%s"
            % (part.total, part.item_count)
        )
    if len({item.item_id for item in part.items}) != part.item_count:
        problems.append("duplicate item ids in signed catalog")
    if any(not item.item_id for item in part.items):
        problems.append("item without data-id")
    if part.total and part.total > 0:
        bad = [item.item_id for item in part.items if not item.signature_valid]
        if bad:
            problems.append("invalid item signatures: %s" % ", ".join(bad))
        if not all(item.signature for item in part.items):
            problems.append("unsigned item(s) in non-empty part")
    if part.manifest_signature_valid is False:
        problems.append("invalid manifest signature")
    return problems
