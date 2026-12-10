"""Loading the stable batch manifest from an intake directory."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any, Iterable

from .model import BatchSpec, ManifestError, parse_bool_flag

MANIFEST_FILENAMES = (
    "batch_manifest.json",
    "batch-manifest.json",
    "batchmanifest.json",
    "manifest.json",
    "batches.json",
    "batch_manifest.csv",
    "batch-manifest.csv",
    "batches.csv",
    "manifest.csv",
)

BATCH_ID_KEYS = (
    "batch_id", "batchid", "batch_no", "batch_number", "batch", "id",
    "批号", "批次号", "批次编号", "批次",
)
PAGES_KEYS = (
    "pages", "page_numbers", "page_number", "required_pages", "work_pages",
    "work_page_numbers", "work_page_nos", "sheet_numbers", "sheet_number",
    "page_nos", "page_no_list", "original_pages",
    "工作页原号", "工作页号", "工作页编号", "原号", "原页号", "页号", "页码",
)
RESEND_KEYS = (
    "resend", "resend_flag", "is_resend", "retransmit", "retransmission",
    "resend_requested", "resent", "重送", "重送标识", "重送标记", "是否重送", "重发",
)
TITLE_KEYS = ("title", "name", "description", "label", "名称", "标题", "说明")

_LIST_CONTAINER_KEYS = ("batches", "batch_list", "items", "data", "orders", "records")


def _pick(mapping: dict[str, Any], keys: Iterable[str], default: Any = None) -> Any:
    lowered = {str(key).strip().casefold(): value for key, value in mapping.items()}
    for key in keys:
        candidate = lowered.get(key.strip().casefold())
        if candidate is not None:
            return candidate
    return default


def split_page_values(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [item for item in value if item is not None and str(item).strip() != ""]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return [value]
    text = str(value).strip()
    if not text:
        return []
    pieces = re_split_pages(text)
    return [piece.strip() for piece in pieces if piece.strip()]


def re_split_pages(text: str) -> list[str]:
    import re

    return [part for part in re.split(r"[,;|、，；\s]+", text) if part]


def spec_from_mapping(mapping: dict[str, Any], source: str | None = None) -> BatchSpec:
    if not isinstance(mapping, dict):
        raise ManifestError("Batch entry must be an object, got %r" % type(mapping).__name__)
    batch_id = _pick(mapping, BATCH_ID_KEYS)
    if batch_id is None or str(batch_id).strip() == "":
        raise ManifestError("Batch entry is missing a stable batch id: %r" % mapping)
    raw_pages = _pick(mapping, PAGES_KEYS, default=[])
    pages = split_page_values(raw_pages)
    if not pages:
        raise ManifestError(
            "Batch %r declares no required original work pages" % batch_id
        )
    resend_value = _pick(mapping, RESEND_KEYS, default=False)
    title = _pick(mapping, TITLE_KEYS)
    return BatchSpec(
        batch_id=str(batch_id).strip(),
        pages=pages,
        resend=parse_bool_flag(resend_value),
        title=str(title) if title is not None else None,
        source=source,
        raw=dict(mapping),
    )


class Manifest:
    """Parsed batch declarations with lookup indexes."""

    def __init__(self, specs: list[BatchSpec] | None = None, source: str | None = None):
        self.source = source
        self.specs: list[BatchSpec] = list(specs or [])
        self.by_id: dict[str, BatchSpec] = {}
        self.page_to_batches: dict[str, list[str]] = {}
        self._index()

    def _index(self) -> None:
        self.by_id.clear()
        self.page_to_batches.clear()
        for spec in self.specs:
            self.by_id[spec.batch_id] = spec
            for key in spec.page_keys:
                owners = self.page_to_batches.setdefault(key, [])
                if spec.batch_id not in owners:
                    owners.append(spec.batch_id)

    def add(self, spec: BatchSpec) -> None:
        self.specs.append(spec)
        self._index()

    def get(self, batch_id: str) -> BatchSpec | None:
        return self.by_id.get(str(batch_id))

    def batch_ids(self) -> list[str]:
        return [spec.batch_id for spec in self.specs]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "batchflow.manifest/1",
            "source": self.source,
            "batches": [spec.to_dict() for spec in self.specs],
        }


def _specs_from_json(payload: Any, source: str) -> list[BatchSpec]:
    if isinstance(payload, Manifest):
        return list(payload.specs)
    if isinstance(payload, BatchSpec):
        return [payload]
    if isinstance(payload, dict):
        for key in _LIST_CONTAINER_KEYS:
            container = payload.get(key)
            if isinstance(container, list):
                return [spec_from_mapping(item, source) for item in container]
        if "batch_id" in payload or any(key in payload for key in BATCH_ID_KEYS):
            return [spec_from_mapping(payload, source)]
        specs: list[BatchSpec] = []
        for batch_id, entry in payload.items():
            if isinstance(entry, dict):
                entry = dict(entry)
                entry.setdefault("batch_id", batch_id)
                specs.append(spec_from_mapping(entry, source))
        return specs
    if isinstance(payload, list):
        return [spec_from_mapping(item, source) for item in payload]
    raise ManifestError("Unsupported manifest payload: %r" % type(payload).__name__)


def _specs_from_csv(text: str, source: str) -> list[BatchSpec]:
    reader = csv.DictReader(io.StringIO(text))
    specs = []
    for row in reader:
        row = {key: value for key, value in row.items() if key is not None}
        if not any(str(value or "").strip() for value in row.values()):
            continue
        specs.append(spec_from_mapping(row, source))
    return specs


def discover_manifest_files(inbox: str | Path) -> list[Path]:
    directory = Path(inbox)
    if not directory.is_dir():
        return []
    found: list[Path] = []
    for name in MANIFEST_FILENAMES:
        candidate = directory / name
        if candidate.is_file():
            found.append(candidate)
    if not found:
        for pattern in ("*manifest*.json", "*manifest*.csv", "*batches*.json"):
            for candidate in sorted(directory.glob(pattern)):
                if candidate.is_file() and candidate not in found:
                    found.append(candidate)
    manifest_dir = directory / "manifests"
    if manifest_dir.is_dir():
        for candidate in sorted(manifest_dir.glob("*.json")):
            if candidate.is_file():
                found.append(candidate)
    return found


def load_manifest(source: str | Path | dict[str, Any] | list[Any] | Manifest | None,
                 *, inbox: str | Path | None = None) -> Manifest:
    """Load a manifest from an explicit source or auto-discover it in ``inbox``.

    Accepted sources are a :class:`Manifest`, a :class:`BatchSpec`, a dict or
    list structure, or a path to a ``.json``/``.csv`` manifest.  When
    ``source`` is None and ``inbox`` is given, the standard intake filenames
    are searched; a missing manifest yields an empty :class:`Manifest` rather
    than raising so that legacy-only intake directories still work.
    """
    if isinstance(source, Manifest):
        return source
    if source is None and inbox is not None:
        files = discover_manifest_files(inbox)
        if not files:
            return Manifest(source=str(inbox))
        specs: list[BatchSpec] = []
        for manifest_file in files:
            specs.extend(load_manifest(manifest_file).specs)
        return Manifest(specs=specs, source=str(inbox))
    if source is None:
        return Manifest()
    if isinstance(source, (dict, list, BatchSpec)):
        return Manifest(specs=_specs_from_json(source, "<inline>"), source="<inline>")
    path = Path(source)
    if not path.exists():
        raise ManifestError("Manifest path does not exist: %s" % path)
    text = path.read_text(encoding="utf-8")
    suffix = path.suffix.lower()
    if suffix == ".csv":
        specs = _specs_from_csv(text, str(path))
    elif suffix in (".json", ""):
        specs = _specs_from_json(json.loads(text), str(path))
    else:
        try:
            payload = json.loads(text)
            specs = _specs_from_json(payload, str(path))
        except json.JSONDecodeError as exc:
            raise ManifestError(
                "Cannot parse manifest %s (unsupported format): %s" % (path, exc)
            ) from exc
    return Manifest(specs=specs, source=str(path))
