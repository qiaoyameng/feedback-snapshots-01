"""Load captured original records and extract embedded JSON from HTML fragments.

For ``html_embedded_json`` configs the production Parsel flow selects a text
node with XPath/CSS and then reads JSON out of that node. Entity decoding is
performed by the HTML parser (Parsel/lxml), so the fragment must be located
first and only then parsed as JSON. Whole-page regex extraction or parsing the
still-escaped source text is explicitly rejected by the replay checks.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from catalog_migration.model import ConfigSpec


class FragmentError(ValueError):
    """Raised when the correct HTML fragment cannot be located or parsed."""


@dataclass
class FragmentReport:
    xpath: str
    selected_text: str
    fragment_index: int
    decoded_ok: bool
    parsed: Any = None
    decoy_results: dict[str, list[str]] = field(default_factory=dict)
    raw_escape_marker: bool = False


@dataclass
class RecordBundle:
    config_id: str
    source_kind: str
    path: Path
    data: Any
    raw_text: str
    fragment: FragmentReport | None = None


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def extract_xpath_texts(html_text: str, xpath: str) -> list[str]:
    """Evaluate an XPath and return text-node strings (entities already decoded).

    Uses Parsel when installed (the production engine) and falls back to lxml
    directly so the toolkit remains runnable in minimal environments.
    """
    try:
        from parsel import Selector  # noqa: PLC0415

        selector = Selector(text=html_text)
        return [str(value) for value in selector.xpath(xpath).getall()]
    except ImportError:
        from lxml import html as lxml_html  # noqa: PLC0415

        root = lxml_html.fromstring(html_text)
        return [str(value) for value in root.xpath(xpath)]


def parse_embedded_json(fragment_text: str) -> Any:
    try:
        return json.loads(fragment_text)
    except json.JSONDecodeError as error:
        raise FragmentError(
            f"selected fragment is not valid JSON after entity decoding: {error}"
        ) from error


def load_record(config: ConfigSpec, records_root: Path) -> RecordBundle:
    path = (
        records_root / config.record
        if not Path(config.record).is_absolute()
        else Path(config.record)
    )
    if not path.exists():
        raise FileNotFoundError(f"record for config {config.id} not found: {path}")
    raw_text = _read_text(path)

    if config.source_kind == "json":
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError as error:
            raise FragmentError(f"record {path} is not valid JSON: {error}") from error
        return RecordBundle(
            config_id=config.id,
            source_kind="json",
            path=path,
            data=data,
            raw_text=raw_text,
        )

    fragment_spec = config.fragment
    if fragment_spec is None:
        raise FragmentError(
            f"html_embedded_json config {config.id} requires a fragment spec"
        )

    matches = extract_xpath_texts(raw_text, fragment_spec.xpath)
    if not matches:
        raise FragmentError(
            f"fragment XPath matched no text nodes for {config.id}: {fragment_spec.xpath}"
        )
    index = fragment_spec.fragment_index
    if index >= len(matches):
        raise FragmentError(
            f"fragment_index {index} out of range: {len(matches)} match(es) for "
            f"{fragment_spec.xpath}"
        )
    selected_text = matches[index]
    parsed = parse_embedded_json(selected_text)

    decoy_results: dict[str, list[str]] = {}
    for decoy_xpath in fragment_spec.decoy_selectors:
        try:
            decoy_results[decoy_xpath] = extract_xpath_texts(raw_text, decoy_xpath)
        except Exception as error:
            decoy_results[decoy_xpath] = [f"<error: {type(error).__name__}: {error}>"]

    raw_escape_marker = (
        ("&quot;" in raw_text) or ("&#34;" in raw_text) or ("&amp;" in raw_text)
    )

    report = FragmentReport(
        xpath=fragment_spec.xpath,
        selected_text=selected_text,
        fragment_index=index,
        decoded_ok=True,
        parsed=parsed,
        decoy_results=decoy_results,
        raw_escape_marker=raw_escape_marker,
    )
    return RecordBundle(
        config_id=config.id,
        source_kind="html_embedded_json",
        path=path,
        data=parsed,
        raw_text=raw_text,
        fragment=report,
    )
