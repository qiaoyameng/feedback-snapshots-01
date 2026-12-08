# Copyright 2026 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
# http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
"""Durable batch migration with new-site metadata propagation.

This module is the batch orchestration layer used by warehouse relocation
jobs.  It sits on top of :class:`s3transfer.manager.TransferManager` and
drives the two real server-side copy paths (single ``CopyObject`` for objects
under the threshold and multipart copy for objects at or above it) while
making sure every migrated destination carries the *new* site metadata that
the migration registry has actually recorded.

The scenario vocabulary maps to the implementation as follows:

* A **batch** is identified by ``batch_id`` and persisted under a state
  directory.  Re-opening the directory with :meth:`MigrationBatch.open`
  reconstructs the batch and its per-item checkpoints; verified items are
  skipped without any metadata or body reads.
* The **migration registry** (:class:`SiteRegistry`) is the set of
  ``(site, version)`` pairs that a new site is allowed to report.  The new
  report only recognizes pairs present in the registry.
* The **two attribute lists** are the tag manifest and the annotation
  manifest (``tags_manifest.json`` and ``annotations_manifest.json``).
  They are keyed by item id and hold the per-target new metadata; two
  objects with identical bodies may therefore carry different attributes.
* **Trusted metadata arriving late** is supported by refreshing the
  manifests (or supplying a metadata provider) between runs.  An item whose
  metadata is not yet available is parked as ``pending_metadata`` after its
  body has been copied and is finished on resume without re-copying.
* Verification separates the outcomes ``verified``, ``pending_review``,
  ``dual_write_mismatch``, ``old_record_incomplete`` and
  ``default_metadata`` (plus ``content_mismatch`` and ``failed``).
* Recovery only issues metadata reads for items that are still involved;
  verified checkpoints are loaded from disk and never touch the client.
  Item state and manifest records stay small; annotation payloads are
  converted and released one item at a time.
"""

from __future__ import annotations

import dataclasses
import datetime as _datetime
import hashlib
import json
import logging
import os
import threading
import uuid
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from s3transfer.manager import TransferConfig, TransferManager

logger = logging.getLogger(__name__)

STATE_VERSION = 1
PLAN_FILENAME = 'plan.json'
BATCH_FILENAME = 'batch.json'
REGISTRY_FILENAME = 'registry.json'
TAGS_MANIFEST_FILENAME = 'tags_manifest.json'
ANNOTATIONS_MANIFEST_FILENAME = 'annotations_manifest.json'
ITEMS_DIRNAME = 'items'
EVENTS_FILENAME = 'events.jsonl'
NEW_REPORT_FILENAME = 'report.json'
LEGACY_REPORT_FILENAME = 'legacy_report.json'

DEFAULT_SITE_TAG_KEY = 'migration-site'
DEFAULT_VERSION_TAG_KEY = 'migration-version'
DEFAULT_BATCH_TAG_KEY = 'migration-batch'
REGISTRATION_ANNOTATION_NAME = 'migration-registration'

# Outcome statuses.
VERIFIED = 'verified'
PENDING_REVIEW = 'pending_review'
PENDING_METADATA = 'pending_metadata'
DUAL_WRITE_MISMATCH = 'dual_write_mismatch'
OLD_RECORD_INCOMPLETE = 'old_record_incomplete'
DEFAULT_METADATA = 'default_metadata'
CONTENT_MISMATCH = 'content_mismatch'
COPY_FAILED = 'copy_failed'
FAILED = 'failed'

# Terminal statuses that mean a re-open must not touch the object again.
TERMINAL_STATUSES = frozenset(
    {
        VERIFIED,
        DUAL_WRITE_MISMATCH,
        OLD_RECORD_INCOMPLETE,
        DEFAULT_METADATA,
        CONTENT_MISMATCH,
        FAILED,
        COPY_FAILED,
        PENDING_REVIEW,
    }
)

# Words that indicate metadata was never replaced with real new-site data.
DEFAULT_WORDS = frozenset(
    {
        '',
        'default',
        'defaults',
        'unknown',
        'unspecified',
        'none',
        'null',
        'n/a',
        'na',
        'legacy',
        'old',
        'old-site',
        'old_site',
        'placeholder',
        'todo',
        'tbd',
        '0',
        'v0',
        'latest',
        '默认',
        '默认词',
        '默认场地',
        '未知',
        '未分配',
        '旧场地',
        '占位',
    }
)


class MigrationError(Exception):
    """Base class for migration batch errors."""


class MigrationStateError(MigrationError):
    """Raised when persisted batch state is missing or inconsistent."""


class RegistryError(MigrationError):
    """Raised when a site/version registration is invalid."""


def now_iso() -> str:
    return _datetime.datetime.now(_datetime.timezone.utc).isoformat()


def is_default_word(value: Any, default_words: Iterable[str] = DEFAULT_WORDS) -> bool:
    if value is None:
        return True
    text = str(value).strip().lower()
    if not text:
        return True
    return text in {str(word).strip().lower() for word in default_words}


def coerce_annotation_payload(payload: Any) -> bytes:
    """Normalize an annotation payload to the bytes expected by S3."""
    if payload is None:
        return b''
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, bytearray):
        return bytes(payload)
    if isinstance(payload, str):
        return payload.encode('utf-8')
    if hasattr(payload, 'read'):
        data = payload.read()
        return coerce_annotation_payload(data)
    return json.dumps(payload, ensure_ascii=False, sort_keys=True).encode(
        'utf-8'
    )


def _json_default(value: Any) -> Any:
    if isinstance(value, (_datetime.datetime, _datetime.date)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        import base64

        return {'__bytes_base64__': base64.b64encode(bytes(value)).decode('ascii')}
    raise TypeError(f'Object of type {type(value).__name__} is not JSON serializable')


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(
        f'.{path.name}.tmp-{os.getpid()}-{threading.get_ident()}'
    )
    try:
        with open(tmp_path, 'w', encoding='utf-8') as handle:
            json.dump(
                data,
                handle,
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
                default=_json_default,
            )
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def read_json_file(path: str | os.PathLike[str]) -> Any:
    with open(path, encoding='utf-8') as handle:
        return json.load(handle)


def read_jsonl_file(path: str | os.PathLike[str]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    with open(path, encoding='utf-8') as handle:
        for line_number, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise MigrationStateError(
                    f'Invalid JSONL at {path}:{line_number}: {exc}'
                ) from exc
            if not isinstance(record, dict):
                raise MigrationStateError(
                    f'Expected an object at {path}:{line_number}'
                )
            records.append(record)
    return records


def normalize_tag_set(tags: Any) -> dict[str, str]:
    """Normalize tags from dict / TagSet list / query string to a dict."""
    if tags is None:
        return {}
    if isinstance(tags, str):
        from urllib.parse import parse_qsl

        return {
            str(key): str(value)
            for key, value in parse_qsl(tags, keep_blank_values=True)
        }
    normalized: dict[str, str] = {}
    if isinstance(tags, dict):
        for key, value in tags.items():
            normalized[str(key)] = '' if value is None else str(value)
        return normalized
    if isinstance(tags, (list, tuple)):
        for entry in tags:
            if isinstance(entry, dict):
                key = entry.get('Key', entry.get('key', entry.get('TagKey')))
                value = entry.get(
                    'Value', entry.get('value', entry.get('TagValue', ''))
                )
            elif isinstance(entry, (list, tuple)) and len(entry) == 2:
                key, value = entry
            else:
                raise MigrationError(f'Unrecognized tag entry: {entry!r}')
            if key is None:
                raise MigrationError(f'Tag entry missing key: {entry!r}')
            normalized[str(key)] = '' if value is None else str(value)
        return normalized
    raise MigrationError(f'Unrecognized tags value: {tags!r}')


def normalize_annotations(annotations: Any) -> list[dict[str, Any]]:
    """Normalize annotation entries to ``[{'name': str, 'payload': Any}]``."""
    if annotations is None:
        return []
    if isinstance(annotations, dict):
        annotations = [
            {'AnnotationName': name, 'AnnotationPayload': payload}
            for name, payload in annotations.items()
        ]
    normalized: list[dict[str, Any]] = []
    if not isinstance(annotations, (list, tuple)):
        raise MigrationError(f'Unrecognized annotations value: {annotations!r}')
    for entry in annotations:
        if not isinstance(entry, dict):
            raise MigrationError(f'Unrecognized annotation entry: {entry!r}')
        name = entry.get(
            'AnnotationName', entry.get('name', entry.get('AnnotationName'))
        )
        if name is None:
            raise MigrationError(f'Annotation entry missing name: {entry!r}')
        if 'AnnotationPayloadBase64' in entry or 'payload_base64' in entry:
            import base64

            encoded = entry.get(
                'AnnotationPayloadBase64', entry.get('payload_base64')
            )
            payload = base64.b64decode(encoded)
        else:
            payload = entry.get(
                'AnnotationPayload',
                entry.get('payload', entry.get('Value', entry.get('value'))),
            )
        normalized.append({'name': str(name), 'payload': payload})
    return normalized


def _item_id_from(record: dict[str, Any]) -> str | None:
    for key in ('id', 'item_id', 'ItemId', 'name'):
        value = record.get(key)
        if value is not None:
            return str(value)
    return None


def load_tags_manifest(path: str | os.PathLike[str]) -> dict[str, dict[str, str]]:
    """Load the tag attribute list keyed by item id.

    Supported shapes::

        {"item-1": {"env": "prod"}}
        {"items": [{"id": "item-1", "tags": {"env": "prod"}}]}
        [{"id": "item-1", "TagSet": [{"Key": "env", "Value": "prod"}]}]
    """
    data = read_json_file(path)
    return _tags_manifest_from_data(data)


def _tags_manifest_from_data(
    data: Any,
) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    if isinstance(data, dict) and 'items' in data and isinstance(
        data['items'], list
    ):
        for entry in data['items']:
            item_id = _item_id_from(entry)
            if item_id is None:
                raise MigrationError('Tag manifest item missing id')
            result[item_id] = normalize_tag_set(
                entry.get('tags', entry.get('TagSet', {}))
            )
        return result
    if isinstance(data, list):
        for entry in data:
            item_id = _item_id_from(entry)
            if item_id is None:
                raise MigrationError('Tag manifest item missing id')
            result[item_id] = normalize_tag_set(
                entry.get('tags', entry.get('TagSet', entry))
            )
        return result
    if isinstance(data, dict):
        for item_id, tags in data.items():
            if isinstance(tags, dict) and 'items' in tags:
                continue
            result[str(item_id)] = normalize_tag_set(tags)
    return result


def load_annotations_manifest(
    path: str | os.PathLike[str],
) -> dict[str, list[dict[str, Any]]]:
    """Load the annotation attribute list keyed by item id."""
    data = read_json_file(path)
    return _annotations_manifest_from_data(data)


def _annotations_manifest_from_data(
    data: Any,
) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = {}
    if isinstance(data, dict) and 'items' in data and isinstance(
        data['items'], list
    ):
        for entry in data['items']:
            item_id = _item_id_from(entry)
            if item_id is None:
                raise MigrationError('Annotation manifest item missing id')
            result[item_id] = normalize_annotations(
                entry.get(
                    'annotations',
                    entry.get('Annotations', entry.get('AnnotationSet')),
                )
            )
        return result
    if isinstance(data, list):
        for entry in data:
            item_id = _item_id_from(entry)
            if item_id is None:
                raise MigrationError('Annotation manifest item missing id')
            result[item_id] = normalize_annotations(
                entry.get('annotations', entry.get('Annotations', entry))
            )
        return result
    if isinstance(data, dict):
        for item_id, annotation_entries in data.items():
            result[str(item_id)] = normalize_annotations(annotation_entries)
    return result


def write_tags_manifest(
    path: str | os.PathLike[str],
    tags_by_item: dict[str, dict[str, str]],
) -> Path:
    payload = {
        'version': STATE_VERSION,
        'kind': 'tags',
        'items': [
            {'id': item_id, 'tags': tags}
            for item_id, tags in tags_by_item.items()
        ],
    }
    path = Path(path)
    _atomic_write_json(path, payload)
    return path


def write_annotations_manifest(
    path: str | os.PathLike[str],
    annotations_by_item: dict[str, list[dict[str, Any]]],
) -> Path:
    items = []
    for item_id, annotation_entries in annotations_by_item.items():
        encoded = []
        for annotation in annotation_entries:
            payload = annotation.get('payload')
            entry: dict[str, Any] = {'AnnotationName': annotation['name']}
            if isinstance(payload, (bytes, bytearray)):
                import base64

                entry['AnnotationPayloadBase64'] = base64.b64encode(
                    bytes(payload)
                ).decode('ascii')
            else:
                entry['AnnotationPayload'] = payload
            encoded.append(entry)
        items.append({'id': item_id, 'annotations': encoded})
    payload = {'version': STATE_VERSION, 'kind': 'annotations', 'items': items}
    path = Path(path)
    _atomic_write_json(path, payload)
    return path


class SiteRegistry:
    """The trusted register of new-site ``(site, version)`` pairs.

    The new report treats a destination's site metadata as recognized only
    when its pair is registered here.
    """

    def __init__(self, entries: Iterable[dict[str, Any] | tuple] | None = None):
        self._entries: dict[tuple[str, str], dict[str, Any]] = {}
        if entries:
            for entry in entries:
                if isinstance(entry, tuple):
                    site, version = entry[0], entry[1]
                    metadata = entry[2] if len(entry) > 2 else {}
                else:
                    site = entry.get('site', entry.get('Site', entry.get('site_id')))
                    version = entry.get(
                        'version', entry.get('Version', entry.get('version_id'))
                    )
                    metadata = {
                        key: value
                        for key, value in entry.items()
                        if key not in ('site', 'Site', 'site_id',
                                       'version', 'Version', 'version_id')
                    }
                self.register(site, version, **metadata)

    def register(self, site: Any, version: Any, **metadata: Any) -> SiteRegistry:
        if site is None or version is None or str(site) == '' or str(version) == '':
            raise RegistryError(
                f'Registration requires non-empty site and version, got '
                f'{site!r}/{version!r}'
            )
        self._entries[(str(site), str(version))] = dict(metadata)
        return self

    def is_registered(self, site: Any, version: Any) -> bool:
        if site is None or version is None:
            return False
        return (str(site), str(version)) in self._entries

    def get(self, site: Any, version: Any) -> dict[str, Any] | None:
        return self._entries.get((str(site), str(version)))

    def pairs(self) -> list[tuple[str, str]]:
        return sorted(self._entries.keys())

    def sites(self) -> list[str]:
        return sorted({site for site, _ in self._entries})

    def __len__(self) -> int:
        return len(self._entries)

    def to_dict(self) -> dict[str, Any]:
        registrations = []
        for (site, version), metadata in sorted(self._entries.items()):
            entry = {'site': site, 'version': version}
            entry.update(metadata)
            registrations.append(entry)
        return {'version': STATE_VERSION, 'registrations': registrations}

    def to_file(self, path: str | os.PathLike[str]) -> Path:
        path = Path(path)
        _atomic_write_json(path, self.to_dict())
        return path

    @classmethod
    def from_dict(cls, data: Any) -> SiteRegistry:
        registry = cls()
        if isinstance(data, SiteRegistry):
            return data
        if isinstance(data, dict) and 'registrations' in data:
            for entry in data['registrations']:
                registry.register(
                    entry.get('site', entry.get('Site')),
                    entry.get('version', entry.get('Version')),
                    **{
                        key: value
                        for key, value in entry.items()
                        if key not in ('site', 'Site', 'version', 'Version')
                    },
                )
            return registry
        if isinstance(data, dict) and 'sites' in data:
            for entry in data['sites']:
                site = entry.get('site', entry.get('Site'))
                versions = entry.get('versions', entry.get('Versions', []))
                for version in versions:
                    registry.register(site, version)
            return registry
        if isinstance(data, dict):
            for site, versions in data.items():
                if isinstance(versions, (list, tuple)):
                    for version in versions:
                        registry.register(site, version)
                else:
                    registry.register(site, versions)
            return registry
        if isinstance(data, list):
            return cls(data)
        raise RegistryError(f'Unrecognized registry data: {data!r}')

    @classmethod
    def from_file(cls, path: str | os.PathLike[str]) -> SiteRegistry:
        return cls.from_dict(read_json_file(path))


def canonicalize_item(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize one batch item record into the internal canonical shape."""
    item_id = _item_id_from(raw)
    if item_id is None:
        raise MigrationError(f'Batch item is missing an id: {raw!r}')

    source = raw.get('source') if isinstance(raw.get('source'), dict) else {}
    destination = (
        raw.get('destination')
        if isinstance(raw.get('destination'), dict)
        else {}
    )
    source_bucket = raw.get('source_bucket', source.get('Bucket', source.get('bucket')))
    source_key = raw.get('source_key', source.get('Key', source.get('key')))
    source_version_id = raw.get(
        'source_version_id',
        raw.get('SourceVersionId', source.get('VersionId', source.get('version_id'))),
    )
    dest_bucket = raw.get('dest_bucket', raw.get('destination_bucket',
                                                 destination.get('Bucket',
                                                                  destination.get('bucket'))))
    dest_key = raw.get('dest_key', raw.get('destination_key',
                                           destination.get('Key',
                                                            destination.get('key'))))
    if not source_bucket or not source_key:
        raise MigrationError(
            f'Item {item_id} is missing source bucket/key: {raw!r}'
        )
    if not dest_bucket or not dest_key:
        raise MigrationError(
            f'Item {item_id} is missing destination bucket/key: {raw!r}'
        )

    common = raw.get('common', raw.get('attributes', raw.get('object_attributes')))
    if common is None:
        common = {}
    if not isinstance(common, dict):
        raise MigrationError(f'Item {item_id} common attributes must be a dict')

    old_record = raw.get('old_record', raw.get('legacy_record'))
    if old_record is not None and not isinstance(old_record, dict):
        raise MigrationError(f'Item {item_id} old_record must be a dict')

    size = raw.get('size', raw.get('Size', raw.get('content_length')))
    if size is not None:
        size = int(size)

    metadata_ready = raw.get('metadata_ready', raw.get('trusted_metadata_ready', True))
    return {
        'id': item_id,
        'source_bucket': str(source_bucket),
        'source_key': str(source_key),
        'source_version_id': (
            str(source_version_id) if source_version_id is not None else None
        ),
        'dest_bucket': str(dest_bucket),
        'dest_key': str(dest_key),
        'size': size,
        'common': {str(key): value for key, value in common.items()},
        'tags': normalize_tag_set(raw.get('tags', raw.get('TagSet'))),
        'annotations': normalize_annotations(
            raw.get('annotations', raw.get('Annotations'))
        ),
        'site': raw.get('site', raw.get('new_site')),
        'version': raw.get('version', raw.get('new_version')),
        'old_record': old_record,
        'old_record_required': list(
            raw.get('old_record_required', raw.get('legacy_required_fields', []))
        ),
        'source_required_fields': list(raw.get('source_required_fields', [])),
        'legacy_tag_keys': list(raw.get('legacy_tag_keys', [])),
        'metadata_ready': bool(metadata_ready),
        'copy_extra_args': dict(raw.get('copy_extra_args', {}) or {}),
    }


def _plan_item_to_jsonable(item: dict[str, Any]) -> dict[str, Any]:
    """Make a canonical plan item JSON-safe while keeping annotation bytes."""
    import base64

    serialized = dict(item)
    annotations = []
    for annotation in item.get('annotations') or []:
        payload = annotation.get('payload')
        entry: dict[str, Any] = {'AnnotationName': annotation['name']}
        if isinstance(payload, (bytes, bytearray)):
            entry['AnnotationPayloadBase64'] = base64.b64encode(
                bytes(payload)
            ).decode('ascii')
        else:
            entry['AnnotationPayload'] = payload
        annotations.append(entry)
    serialized['annotations'] = annotations
    return serialized


@dataclasses.dataclass
class ItemResult:
    item_id: str
    status: str
    reasons: list[str] = dataclasses.field(default_factory=list)
    copied: bool = False
    copy_path: str | None = None
    metadata_reads: int = 0
    state: dict[str, Any] = dataclasses.field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == VERIFIED

    def to_dict(self) -> dict[str, Any]:
        return {
            'item_id': self.item_id,
            'status': self.status,
            'reasons': self.reasons,
            'copied': self.copied,
            'copy_path': self.copy_path,
            'metadata_reads': self.metadata_reads,
        }


@dataclasses.dataclass
class BatchRunResult:
    batch_id: str
    results: list[ItemResult]
    counts: dict[str, int]
    report_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            'batch_id': self.batch_id,
            'counts': self.counts,
            'report_path': self.report_path,
            'results': [result.to_dict() for result in self.results],
        }


class CheckpointStore:
    """Durable per-item checkpoint storage under a batch state directory."""

    def __init__(self, state_dir: str | os.PathLike[str]):
        self.state_dir = Path(state_dir)
        self.items_dir = self.state_dir / ITEMS_DIRNAME
        self.items_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._event_lock = threading.Lock()

    def path(self, filename: str) -> Path:
        return self.state_dir / filename

    def init_batch(self, batch_id: str, config: dict[str, Any]) -> Path:
        path = self.path(BATCH_FILENAME)
        if path.exists():
            return path
        payload = {
            'version': STATE_VERSION,
            'batch_id': batch_id,
            'created_at': now_iso(),
            'config': config,
            'manifest_files': {
                'plan': PLAN_FILENAME,
                'registry': REGISTRY_FILENAME,
                'tags': TAGS_MANIFEST_FILENAME,
                'annotations': ANNOTATIONS_MANIFEST_FILENAME,
            },
        }
        _atomic_write_json(path, payload)
        return path

    def read_batch(self) -> dict[str, Any]:
        path = self.path(BATCH_FILENAME)
        if not path.exists():
            raise MigrationStateError(
                f'No batch metadata at {path}; create the batch first'
            )
        return read_json_file(path)

    @staticmethod
    def item_state_path(items_dir: Path, item_id: str) -> Path:
        digest = hashlib.sha1(item_id.encode('utf-8')).hexdigest()
        return items_dir / f'{digest}.json'

    def save_state(self, record: dict[str, Any]) -> Path:
        with self._lock:
            path = self.item_state_path(self.items_dir, record['item_id'])
            _atomic_write_json(path, record)
            return path

    def load_states(self) -> dict[str, dict[str, Any]]:
        states: dict[str, dict[str, Any]] = {}
        for path in sorted(self.items_dir.glob('*.json')):
            record = read_json_file(path)
            item_id = record.get('item_id')
            if item_id:
                states[str(item_id)] = record
        return states

    def append_event(self, event: dict[str, Any]) -> None:
        event = dict(event)
        event.setdefault('at', now_iso())
        line = json.dumps(event, ensure_ascii=False, sort_keys=True)
        with self._event_lock:
            with open(self.path(EVENTS_FILENAME), 'a', encoding='utf-8') as handle:
                handle.write(line + '\n')
                handle.flush()
                os.fsync(handle.fileno())

    def write_report(self, filename: str, data: dict[str, Any]) -> Path:
        path = self.path(filename)
        _atomic_write_json(path, data)
        return path


def classify_verification(
    item: dict[str, Any],
    observed: dict[str, Any],
    registry: SiteRegistry,
    *,
    batch_id: str | None = None,
    site_tag_key: str = DEFAULT_SITE_TAG_KEY,
    version_tag_key: str = DEFAULT_VERSION_TAG_KEY,
    batch_tag_key: str = DEFAULT_BATCH_TAG_KEY,
    default_words: Iterable[str] = DEFAULT_WORDS,
    require_batch_marker: bool = True,
    applied: dict[str, Any] | None = None,
) -> tuple[str, list[str], dict[str, Any]]:
    """Classify one verified item into a separable outcome.

    Returns ``(status, reasons, details)``.  The precedence is intentional:
    body/content integrity first, then old-record completeness, then
    cross-channel write consistency, then default placeholders, then
    registry/batch identity, and finally ``verified``.
    """
    reasons: list[str] = []
    details: dict[str, Any] = {}

    source = observed.get('source') or {}
    dest_head = observed.get('head') or {}
    tags = observed.get('tags') or {}
    registration = observed.get('registration')

    expected_size = item.get('size')
    source_size = source.get('ContentLength')
    if expected_size is None:
        expected_size = source_size
    dest_size = dest_head.get('ContentLength')
    if expected_size is not None and dest_size is not None:
        if int(dest_size) != int(expected_size):
            reasons.append(
                f'size_mismatch: expected {expected_size}, got {dest_size}'
            )

    source_etag = source.get('ETag')
    dest_etag = dest_head.get('ETag')
    if (
        source_etag
        and dest_etag
        and '-' not in str(source_etag)
        and '-' not in str(dest_etag)
        and str(source_etag).strip('"') != str(dest_etag).strip('"')
    ):
        reasons.append(
            f'etag_mismatch: source {source_etag} destination {dest_etag}'
        )

    for field, expected in (item.get('common') or {}).items():
        actual = dest_head.get(field)
        if field == 'Metadata' and isinstance(expected, dict):
            actual = dest_head.get('Metadata') or {}
            if {str(k): str(v) for k, v in expected.items()} != {
                str(k): str(v) for k, v in actual.items()
            }:
                reasons.append('attribute_mismatch:Metadata')
        elif actual is not None and str(actual) != str(expected):
            reasons.append(
                f'attribute_mismatch:{field}: expected {expected!r} got {actual!r}'
            )

    if reasons and any(
        reason.startswith(('size_mismatch', 'etag_mismatch'))
        or reason.startswith('attribute_mismatch')
        for reason in reasons
    ):
        return CONTENT_MISMATCH, reasons, details

    missing_old: list[str] = []
    old_record = item.get('old_record')
    required_old = list(item.get('old_record_required') or [])
    if old_record is not None:
        for field in required_old:
            value = old_record.get(field)
            if value is None or value == '' or value == [] or value == {}:
                missing_old.append(f'old_record.{field}')
    for field in item.get('source_required_fields') or []:
        value = source.get(field)
        if value is None or value == '':
            missing_old.append(f'source.{field}')
    for key in item.get('legacy_tag_keys') or []:
        source_tags = observed.get('source_tags') or {}
        if key not in source_tags:
            missing_old.append(f'source_tag.{key}')
    if missing_old:
        reasons.extend(f'old_record_missing:{name}' for name in missing_old)
        return OLD_RECORD_INCOMPLETE, reasons, details

    tag_site = tags.get(site_tag_key)
    tag_version = tags.get(version_tag_key)
    ann_site = registration.get('site') if isinstance(registration, dict) else None
    ann_version = (
        registration.get('version') if isinstance(registration, dict) else None
    )
    details['tag_registration'] = {'site': tag_site, 'version': tag_version}
    details['annotation_registration'] = {
        'site': ann_site,
        'version': ann_version,
    }

    if tag_site is not None and ann_site is not None:
        if str(tag_site) != str(ann_site) or str(tag_version) != str(ann_version):
            reasons.append(
                'registration_channels_disagree: '
                f'tags=({tag_site!r},{tag_version!r}) '
                f'annotations=({ann_site!r},{ann_version!r})'
            )
    if reasons:
        return DUAL_WRITE_MISMATCH, reasons, details

    applied = applied or {}
    expected_site = applied.get('site', item.get('site'))
    expected_version = applied.get('version', item.get('version'))
    if expected_site is not None and tag_site is not None and str(tag_site) != str(
        expected_site
    ):
        reasons.append(
            f'tag_readback_site_mismatch: expected {expected_site!r} '
            f'got {tag_site!r}'
        )
    if (
        expected_version is not None
        and tag_version is not None
        and str(tag_version) != str(expected_version)
    ):
        reasons.append(
            f'tag_readback_version_mismatch: expected {expected_version!r} '
            f'got {tag_version!r}'
        )
    if reasons:
        return DUAL_WRITE_MISMATCH, reasons, details

    observed_site = tag_site if tag_site is not None else ann_site
    observed_version = tag_version if tag_version is not None else ann_version
    details['observed_site'] = observed_site
    details['observed_version'] = observed_version

    if is_default_word(observed_site, default_words) or is_default_word(
        observed_version, default_words
    ):
        reasons.append(
            'metadata_only_default_words: '
            f'site={observed_site!r} version={observed_version!r}'
        )
        return DEFAULT_METADATA, reasons, details

    registered = registry.is_registered(observed_site, observed_version)
    details['registry_registered'] = registered
    if not registered:
        reasons.append(
            f'site_version_not_registered: '
            f'{observed_site!r}/{observed_version!r}'
        )
        return PENDING_REVIEW, reasons, details

    if require_batch_marker and batch_id:
        marker = tags.get(batch_tag_key)
        if marker != batch_id:
            reasons.append(
                'batch_identity_unconfirmed: '
                f'batch marker {batch_tag_key}={marker!r} != {batch_id!r}; '
                'body match alone does not identify this batch target'
            )
            return PENDING_REVIEW, reasons, details

    details['registry_registered'] = True
    return VERIFIED, reasons, details


class MigrationBatch:
    """A durable migration batch with copy, metadata apply and recovery.

    Use :meth:`create` to start a new batch and :meth:`open` to re-open a
    persisted batch (a real restart: checkpoints and manifests are read from
    disk).  Call :meth:`run` (or :meth:`resume`) to process every item;
    items already ``verified`` are skipped with no client calls.
    """

    def __init__(
        self,
        state_dir: str | os.PathLike[str],
        *,
        batch_id: str,
        client: Any = None,
        manager: TransferManager | None = None,
        source_client: Any = None,
        registry: SiteRegistry | None = None,
        config: TransferConfig | None = None,
        threshold: int = 8 * 1024 * 1024,
        chunksize: int = 8 * 1024 * 1024,
        max_request_concurrency: int = 10,
        workers: int = 1,
        site_tag_key: str = DEFAULT_SITE_TAG_KEY,
        version_tag_key: str = DEFAULT_VERSION_TAG_KEY,
        batch_tag_key: str = DEFAULT_BATCH_TAG_KEY,
        registration_annotation: str = REGISTRATION_ANNOTATION_NAME,
        default_words: Iterable[str] = DEFAULT_WORDS,
        stamp_batch_id: bool = True,
        require_batch_marker: bool = True,
        metadata_provider: Callable[[dict[str, Any]], dict[str, Any] | None]
        | None = None,
        owns_manager: bool = False,
        batch_meta: dict[str, Any] | None = None,
    ):
        self.state_dir = Path(state_dir)
        self.store = CheckpointStore(self.state_dir)
        self.batch_id = batch_id
        self.registry = registry or SiteRegistry()
        self.source_client = source_client
        self.workers = max(1, int(workers))
        self.site_tag_key = site_tag_key
        self.version_tag_key = version_tag_key
        self.batch_tag_key = batch_tag_key
        self.registration_annotation = registration_annotation
        self.default_words = tuple(default_words)
        self.stamp_batch_id = stamp_batch_id
        self.require_batch_marker = require_batch_marker
        self.metadata_provider = metadata_provider
        self._owns_manager = owns_manager

        if manager is not None:
            self.manager = manager
            self.client = client or getattr(manager, 'client', None)
        elif client is not None:
            if config is None:
                config = TransferConfig(
                    multipart_threshold=threshold,
                    multipart_chunksize=chunksize,
                    max_request_concurrency=max_request_concurrency,
                )
            self.manager = TransferManager(client, config=config)
            self.client = client
            self._owns_manager = True
        else:
            self.manager = None
            self.client = None

        self.config = config
        self._batch_meta = batch_meta or {}
        self._states: dict[str, dict[str, Any]] = {}
        self._plan_items: list[dict[str, Any]] = []
        self._tags_cache: dict[str, dict[str, str]] | None = None
        self._annotations_cache: dict[str, list[dict[str, Any]]] | None = None
        self.read_counts: dict[str, int] = {}
        self.total_metadata_reads = 0
        self._run_lock = threading.RLock()

    # ------------------------------------------------------------------
    # Construction / persistence
    # ------------------------------------------------------------------
    @classmethod
    def create(
        cls,
        state_dir: str | os.PathLike[str],
        items: Iterable[dict[str, Any]],
        *,
        batch_id: str | None = None,
        client: Any = None,
        manager: TransferManager | None = None,
        source_client: Any = None,
        registry: SiteRegistry | dict[str, Any] | None = None,
        tags: dict[str, dict[str, str]] | None = None,
        annotations: dict[str, list[dict[str, Any]]] | None = None,
        config: TransferConfig | None = None,
        threshold: int = 8 * 1024 * 1024,
        chunksize: int = 8 * 1024 * 1024,
        workers: int = 1,
        **kwargs: Any,
    ) -> MigrationBatch:
        state_dir = Path(state_dir)
        state_dir.mkdir(parents=True, exist_ok=True)
        store = CheckpointStore(state_dir)
        batch_id = batch_id or f'migration-batch-{uuid.uuid4().hex[:12]}'
        canonical_items = [canonicalize_item(item) for item in items]

        tags_by_item: dict[str, dict[str, str]] = {}
        annotations_by_item: dict[str, list[dict[str, Any]]] = {}
        for item in canonical_items:
            if item['tags']:
                tags_by_item.setdefault(item['id'], {}).update(item['tags'])
            if item['annotations']:
                annotations_by_item[item['id']] = list(item['annotations'])
        if tags:
            for item_id, item_tags in tags.items():
                tags_by_item.setdefault(str(item_id), {}).update(
                    normalize_tag_set(item_tags)
                )
        if annotations:
            for item_id, item_annotations in annotations.items():
                annotations_by_item[str(item_id)] = normalize_annotations(
                    item_annotations
                )

        registry_obj = cls._coerce_registry(registry, state_dir)
        _atomic_write_json(
            store.path(PLAN_FILENAME),
            {
                'version': STATE_VERSION,
                'batch_id': batch_id,
                'created_at': now_iso(),
                'items': [
                    _plan_item_to_jsonable(item) for item in canonical_items
                ],
            },
        )
        write_tags_manifest(store.path(TAGS_MANIFEST_FILENAME), tags_by_item)
        write_annotations_manifest(
            store.path(ANNOTATIONS_MANIFEST_FILENAME), annotations_by_item
        )
        registry_obj.to_file(store.path(REGISTRY_FILENAME))
        store.init_batch(
            batch_id,
            {
                'threshold': threshold,
                'chunksize': chunksize,
                'workers': workers,
                'site_tag_key': kwargs.get('site_tag_key', DEFAULT_SITE_TAG_KEY),
                'version_tag_key': kwargs.get(
                    'version_tag_key', DEFAULT_VERSION_TAG_KEY
                ),
                'batch_tag_key': kwargs.get(
                    'batch_tag_key', DEFAULT_BATCH_TAG_KEY
                ),
            },
        )

        batch = cls(
            state_dir,
            batch_id=batch_id,
            client=client,
            manager=manager,
            source_client=source_client,
            registry=registry_obj,
            config=config,
            threshold=threshold,
            chunksize=chunksize,
            workers=workers,
            **kwargs,
        )
        batch._plan_items = canonical_items
        return batch

    @classmethod
    def open(
        cls,
        state_dir: str | os.PathLike[str],
        *,
        client: Any = None,
        manager: TransferManager | None = None,
        source_client: Any = None,
        registry: SiteRegistry | dict[str, Any] | None = None,
        config: TransferConfig | None = None,
        **kwargs: Any,
    ) -> MigrationBatch:
        """Re-open a persisted batch from disk (a real restart)."""
        state_dir = Path(state_dir)
        store = CheckpointStore(state_dir)
        batch_meta = store.read_batch()
        batch_id = batch_meta['batch_id']
        registry_obj = cls._coerce_registry(registry, state_dir)
        batch = cls(
            state_dir,
            batch_id=batch_id,
            client=client,
            manager=manager,
            source_client=source_client,
            registry=registry_obj,
            config=config,
            batch_meta=batch_meta,
            **kwargs,
        )
        batch._states = store.load_states()
        plan_path = store.path(PLAN_FILENAME)
        if plan_path.exists():
            plan_data = read_json_file(plan_path)
            batch._plan_items = [
                canonicalize_item(item) for item in plan_data.get('items', [])
            ]
        return batch

    @staticmethod
    def _coerce_registry(
        registry: SiteRegistry | dict[str, Any] | None, state_dir: Path
    ) -> SiteRegistry:
        if isinstance(registry, SiteRegistry):
            return registry
        if registry is not None:
            return SiteRegistry.from_dict(registry)
        registry_path = state_dir / REGISTRY_FILENAME
        if registry_path.exists():
            return SiteRegistry.from_file(registry_path)
        return SiteRegistry()

    def close(self) -> None:
        if self._owns_manager and self.manager is not None:
            self.manager.shutdown()

    def refresh_metadata(self) -> None:
        """Reload the two attribute lists and plan from disk.

        Used after a trusted source supplements metadata for items that were
        parked as ``pending_metadata`` mid-migration.
        """
        self._tags_cache = None
        self._annotations_cache = None
        plan_path = self.store.path(PLAN_FILENAME)
        if plan_path.exists():
            plan_data = read_json_file(plan_path)
            self._plan_items = [
                canonicalize_item(item) for item in plan_data.get('items', [])
            ]

    # ------------------------------------------------------------------
    # Manifest merging
    # ------------------------------------------------------------------
    def _tags_manifest(self) -> dict[str, dict[str, str]]:
        if self._tags_cache is None:
            path = self.store.path(TAGS_MANIFEST_FILENAME)
            self._tags_cache = (
                load_tags_manifest(path) if path.exists() else {}
            )
        return self._tags_cache

    def _annotations_manifest(self) -> dict[str, list[dict[str, Any]]]:
        if self._annotations_cache is None:
            path = self.store.path(ANNOTATIONS_MANIFEST_FILENAME)
            self._annotations_cache = (
                load_annotations_manifest(path) if path.exists() else {}
            )
        return self._annotations_cache

    def _iter_plan_items(self) -> Iterator[dict[str, Any]]:
        for base in self._plan_items:
            yield self._merge_manifest_metadata(base)

    def _merge_manifest_metadata(self, item: dict[str, Any]) -> dict[str, Any]:
        merged = dict(item)
        manifest_tags = self._tags_manifest().get(item['id'])
        if manifest_tags:
            combined = dict(merged.get('tags') or {})
            combined.update(manifest_tags)
            merged['tags'] = combined
        manifest_annotations = self._annotations_manifest().get(item['id'])
        if manifest_annotations:
            existing_names = {
                annotation['name'] for annotation in merged.get('annotations', [])
            }
            merged['annotations'] = list(merged.get('annotations') or [])
            for annotation in manifest_annotations:
                if annotation['name'] not in existing_names:
                    merged['annotations'].append(annotation)
                    existing_names.add(annotation['name'])
        if self.metadata_provider is not None:
            extra = self.metadata_provider(item)
            if extra:
                if extra.get('tags'):
                    combined = dict(merged['tags'])
                    combined.update(normalize_tag_set(extra['tags']))
                    merged['tags'] = combined
                if extra.get('annotations'):
                    merged['annotations'] = merged['annotations'] + normalize_annotations(
                        extra['annotations']
                    )
                if extra.get('site') is not None:
                    merged['site'] = extra['site']
                if extra.get('version') is not None:
                    merged['version'] = extra['version']
                if 'metadata_ready' in extra:
                    merged['metadata_ready'] = bool(extra['metadata_ready'])
        return merged

    # ------------------------------------------------------------------
    # Client helpers
    # ------------------------------------------------------------------
    def _require_client(self) -> Any:
        if self.client is None:
            raise MigrationError(
                'A client or manager is required to run the migration'
            )
        return self.client

    def _read_call(self, item_id: str, method: str, **kwargs: Any) -> Any:
        client = self._require_client()
        self.total_metadata_reads += 1
        self.read_counts[item_id] = self.read_counts.get(item_id, 0) + 1
        state = self._states.get(item_id)
        if state is not None:
            state['metadata_reads'] = self.read_counts[item_id]
        return getattr(client, method)(**kwargs)

    # ------------------------------------------------------------------
    # Run / resume
    # ------------------------------------------------------------------
    def run(self, items: Iterable[dict[str, Any]] | None = None) -> BatchRunResult:
        with self._run_lock:
            if items is None:
                plan_items = list(self._iter_plan_items())
            else:
                plan_items = [
                    self._merge_manifest_metadata(canonicalize_item(item))
                    for item in items
                ]

            results: list[ItemResult] = []
            if self.workers > 1 and len(plan_items) > 1:
                with ThreadPoolExecutor(max_workers=self.workers) as executor:
                    futures = {
                        executor.submit(self._process_item, item): item['id']
                        for item in plan_items
                    }
                    for future in as_completed(futures):
                        results.append(future.result())
                results.sort(key=lambda result: result.item_id)
            else:
                for item in plan_items:
                    results.append(self._process_item(item))

            counts: dict[str, int] = {}
            for result in results:
                counts[result.status] = counts.get(result.status, 0) + 1
            report_path = self.write_new_report(results)
            return BatchRunResult(
                batch_id=self.batch_id,
                results=results,
                counts=counts,
                report_path=str(report_path),
            )

    def resume(self, items: Iterable[dict[str, Any]] | None = None) -> BatchRunResult:
        """Continue a re-opened batch; verified items are skipped untouched."""
        return self.run(items=items)

    def inspect(
        self, item_ids: Iterable[str] | None = None
    ) -> list[ItemResult]:
        """Read-only recovery inspection of current destination state.

        Issues metadata reads (never body reads) for the requested items and
        classifies what is actually at the bound targets.  Unlike :meth:`run`
        it never copies or writes metadata, so it is the probe used after a
        real re-open to decide whether an existing object is this batch's
        correct target.  A body that merely happens to match but lacks the
        registered new site/version or the batch marker yields
        ``pending_review`` rather than ``verified``.
        """
        wanted = set(item_ids) if item_ids is not None else None
        items = list(self._iter_plan_items())
        results: list[ItemResult] = []
        for item in items:
            if wanted is not None and item['id'] not in wanted:
                continue
            item_id = item['id']
            state = self._states.get(item_id) or self._new_state(item)
            try:
                observed = self._observe(item)
                status, reasons, details = classify_verification(
                    item,
                    observed,
                    self.registry,
                    batch_id=self.batch_id,
                    site_tag_key=self.site_tag_key,
                    version_tag_key=self.version_tag_key,
                    batch_tag_key=self.batch_tag_key,
                    default_words=self.default_words,
                    require_batch_marker=self.require_batch_marker,
                    applied={'site': None, 'version': None},
                )
                state['status'] = status
                state['reasons'] = reasons
                state['classification'] = details
                state['observed'] = observed
                state['inspected_at'] = now_iso()
                self._states[item_id] = state
                results.append(
                    ItemResult(
                        item_id=item_id,
                        status=status,
                        reasons=reasons,
                        copied=bool(state.get('copied')),
                        copy_path=state.get('copy_path'),
                        metadata_reads=self.read_counts.get(item_id, 0),
                        state=state,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - isolate inspection errors
                results.append(
                    ItemResult(
                        item_id=item_id,
                        status=FAILED,
                        reasons=[f'{type(exc).__name__}: {exc}'],
                        metadata_reads=self.read_counts.get(item_id, 0),
                        state=state,
                    )
                )
        return results

    def _new_state(self, item: dict[str, Any]) -> dict[str, Any]:
        return {
            'version': STATE_VERSION,
            'batch_id': self.batch_id,
            'item_id': item['id'],
            'source': {
                'Bucket': item['source_bucket'],
                'Key': item['source_key'],
                'VersionId': item['source_version_id'],
            },
            'destination': {
                'Bucket': item['dest_bucket'],
                'Key': item['dest_key'],
            },
            'status': None,
            'reasons': [],
            'copied': False,
            'copy_path': None,
            'metadata_reads': 0,
            'attempts': 0,
            'created_at': now_iso(),
        }

    def _process_item(self, item: dict[str, Any]) -> ItemResult:
        item_id = item['id']
        existing = self._states.get(item_id)
        if existing is not None and existing.get('status') == VERIFIED:
            # Recovery invariant: a verified checkpoint is authoritative.
            # Re-opening must not issue any metadata or body reads for it.
            return ItemResult(
                item_id=item_id,
                status=VERIFIED,
                reasons=list(existing.get('reasons', [])),
                copied=bool(existing.get('copied')),
                copy_path=existing.get('copy_path'),
                metadata_reads=int(existing.get('metadata_reads', 0)),
                state=existing,
            )
        state = existing or self._new_state(item)
        state['attempts'] = int(state.get('attempts', 0)) + 1
        try:
            if not state.get('copied'):
                copy_path = self._copy_item(item)
                state['copied'] = True
                state['copy_path'] = copy_path
                state['copied_at'] = now_iso()
                self._persist_state(state, event='copied')

            spec = self._resolve_expected_metadata(item)
            if not self._metadata_available(item, spec):
                state['status'] = PENDING_METADATA
                state['reasons'] = ['trusted_metadata_not_available']
                state['updated_at'] = now_iso()
                self._persist_state(state, event=PENDING_METADATA)
                return ItemResult(
                    item_id=item_id,
                    status=PENDING_METADATA,
                    reasons=list(state['reasons']),
                    copied=True,
                    copy_path=state.get('copy_path'),
                    metadata_reads=state.get('metadata_reads', 0),
                    state=state,
                )

            self._apply_new_metadata(item, spec)
            observed = self._observe(item)
            state['observed'] = observed

            applied = {
                'site': spec.get('site') or item.get('site'),
                'version': spec.get('version') or item.get('version'),
            }
            status, reasons, details = classify_verification(
                item,
                observed,
                self.registry,
                batch_id=self.batch_id,
                site_tag_key=self.site_tag_key,
                version_tag_key=self.version_tag_key,
                batch_tag_key=self.batch_tag_key,
                default_words=self.default_words,
                require_batch_marker=self.require_batch_marker,
                applied=applied,
            )
            state['status'] = status
            state['reasons'] = reasons
            state['classification'] = details
            state['registry'] = {
                'site': details.get('observed_site'),
                'version': details.get('observed_version'),
                'registered': bool(details.get('registry_registered')),
            }
            state['updated_at'] = now_iso()
            self._persist_state(state, event=status)
            return ItemResult(
                item_id=item_id,
                status=status,
                reasons=reasons,
                copied=True,
                copy_path=state.get('copy_path'),
                metadata_reads=self.read_counts.get(item_id, 0),
                state=state,
            )
        except Exception as exc:  # noqa: BLE001 - batch must isolate item errors
            logger.exception('Migration item %s failed', item_id)
            state['status'] = FAILED
            state['reasons'] = [f'{type(exc).__name__}: {exc}']
            state['error'] = repr(exc)
            state['updated_at'] = now_iso()
            self._persist_state(state, event=FAILED)
            return ItemResult(
                item_id=item_id,
                status=FAILED,
                reasons=list(state['reasons']),
                copied=bool(state.get('copied')),
                copy_path=state.get('copy_path'),
                metadata_reads=self.read_counts.get(item_id, 0),
                state=state,
            )

    def _persist_state(self, state: dict[str, Any], event: str) -> None:
        self._states[state['item_id']] = state
        self.store.save_state(state)
        self.store.append_event(
            {
                'batch_id': self.batch_id,
                'item_id': state['item_id'],
                'event': event,
                'status': state.get('status'),
            }
        )

    # ------------------------------------------------------------------
    # Copy through the real s3transfer manager (both copy paths)
    # ------------------------------------------------------------------
    def _copy_item(self, item: dict[str, Any]) -> str:
        if self.manager is None:
            if self.client is None:
                raise MigrationError('A client or manager is required to copy')
            config = TransferConfig(
                multipart_threshold=self.config.multipart_threshold
                if self.config is not None
                else 8 * 1024 * 1024,
                multipart_chunksize=self.config.multipart_chunksize
                if self.config is not None
                else 8 * 1024 * 1024,
            )
            self.manager = TransferManager(self.client, config=config)
            self._owns_manager = True

        copy_source = {'Bucket': item['source_bucket'], 'Key': item['source_key']}
        if item['source_version_id']:
            copy_source['VersionId'] = item['source_version_id']
        extra_args = dict(item.get('copy_extra_args') or {})
        future = self.manager.copy(
            copy_source=copy_source,
            bucket=item['dest_bucket'],
            key=item['dest_key'],
            extra_args=extra_args,
            source_client=self.source_client,
        )
        future.result()
        if item.get('size') is not None:
            return (
                'multipart_copy'
                if int(item['size']) >= self._threshold()
                else 'copy_object'
            )
        return 'copy'

    def _threshold(self) -> int:
        if self.manager is not None and getattr(self.manager, 'config', None):
            return int(self.manager.config.multipart_threshold)
        if self.config is not None:
            return int(self.config.multipart_threshold)
        return 8 * 1024 * 1024

    # ------------------------------------------------------------------
    # New metadata (the payload sent to the old objects' destinations)
    # ------------------------------------------------------------------
    def _resolve_expected_metadata(self, item: dict[str, Any]) -> dict[str, Any]:
        tags = dict(item.get('tags') or {})
        annotations = list(item.get('annotations') or [])
        site = item.get('site')
        version = item.get('version')

        if site is not None:
            tags.setdefault(self.site_tag_key, str(site))
        if version is not None:
            tags.setdefault(self.version_tag_key, str(version))
        if self.stamp_batch_id and self.batch_id:
            tags.setdefault(self.batch_tag_key, self.batch_id)

        if site is not None and version is not None:
            names = {annotation['name'] for annotation in annotations}
            if self.registration_annotation not in names:
                annotations.append(
                    {
                        'name': self.registration_annotation,
                        'payload': {
                            'site': str(site),
                            'version': str(version),
                            'batch_id': self.batch_id,
                        },
                    }
                )
        return {'tags': tags, 'annotations': annotations, 'site': site,
                'version': version}

    def _spec_has_trusted_metadata(
        self, item: dict[str, Any], spec: dict[str, Any]
    ) -> bool:
        if item.get('site') is not None and item.get('version') is not None:
            return True
        tags = spec.get('tags') or {}
        if tags.get(self.site_tag_key) and tags.get(self.version_tag_key):
            return True
        meaningful_tags = {
            key: value
            for key, value in tags.items()
            if key != self.batch_tag_key
            and not is_default_word(value, self.default_words)
        }
        if meaningful_tags:
            return True
        if spec.get('annotations'):
            return True
        return False

    def _metadata_available(
        self, item: dict[str, Any], spec: dict[str, Any]
    ) -> bool:
        # Items marked not-ready at plan time are parked until the refreshed
        # attribute lists or a metadata provider actually deliver trusted
        # metadata (the mid-migration supplement case).
        if item.get('metadata_ready', True) is False:
            return self._spec_has_trusted_metadata(item, spec)
        return True

    def _apply_new_metadata(
        self, item: dict[str, Any], spec: dict[str, Any]
    ) -> None:
        client = self._require_client()
        destination_bucket = item['dest_bucket']
        destination_key = item['dest_key']
        tags = spec.get('tags') or {}
        if tags:
            client.put_object_tagging(
                Bucket=destination_bucket,
                Key=destination_key,
                Tagging={
                    'TagSet': [
                        {'Key': str(key), 'Value': str(value)}
                        for key, value in tags.items()
                    ]
                },
            )
        for annotation in spec.get('annotations') or []:
            client.put_object_annotation(
                Bucket=destination_bucket,
                Key=destination_key,
                AnnotationName=annotation['name'],
                AnnotationPayload=coerce_annotation_payload(
                    annotation.get('payload')
                ),
            )

    # ------------------------------------------------------------------
    # Read-back verification (metadata only; never the object body)
    # ------------------------------------------------------------------
    def _observe(self, item: dict[str, Any]) -> dict[str, Any]:
        item_id = item['id']
        dest_bucket = item['dest_bucket']
        dest_key = item['dest_key']
        source_bucket = item['source_bucket']
        source_key = item['source_key']

        dest_head = self._read_call(
            item_id, 'head_object', Bucket=dest_bucket, Key=dest_key
        )
        tagging_response = self._read_call(
            item_id,
            'get_object_tagging',
            Bucket=dest_bucket,
            Key=dest_key,
        )
        tags = normalize_tag_set(tagging_response.get('TagSet', []))

        annotation_list = self._read_call(
            item_id,
            'list_object_annotations',
            Bucket=dest_bucket,
            Key=dest_key,
        )
        annotation_names = [
            annotation['AnnotationName']
            for annotation in annotation_list.get('Annotations', [])
        ]
        registration = None
        if self.registration_annotation in annotation_names:
            annotation_response = self._read_call(
                item_id,
                'get_object_annotation',
                Bucket=dest_bucket,
                Key=dest_key,
                AnnotationName=self.registration_annotation,
            )
            payload = annotation_response.get('AnnotationPayload')
            data = payload.read() if hasattr(payload, 'read') else payload
            if isinstance(data, bytes):
                data = data.decode('utf-8')
            try:
                registration = json.loads(data)
            except (TypeError, json.JSONDecodeError):
                registration = {'_raw': data}

        source_request: dict[str, Any] = {
            'Bucket': source_bucket,
            'Key': source_key,
        }
        if item.get('source_version_id'):
            source_request['VersionId'] = item['source_version_id']
        source_head = self._read_call(item_id, 'head_object', **source_request)

        source_tags: dict[str, str] = {}
        if item.get('legacy_tag_keys'):
            source_tagging = self._read_call(
                item_id,
                'get_object_tagging',
                Bucket=source_bucket,
                Key=source_key,
                **(
                    {'VersionId': item['source_version_id']}
                    if item.get('source_version_id')
                    else {}
                ),
            )
            source_tags = normalize_tag_set(source_tagging.get('TagSet', []))

        return {
            'head': dest_head,
            'tags': tags,
            'annotation_names': annotation_names,
            'registration': registration,
            'source': source_head,
            'source_tags': source_tags,
        }

    # ------------------------------------------------------------------
    # Reports
    # ------------------------------------------------------------------
    def write_new_report(
        self, results: list[ItemResult] | None = None
    ) -> Path:
        states = list(self._states.values())
        counts: dict[str, int] = {}
        recognized: list[dict[str, Any]] = []
        exceptions: dict[str, list[str]] = {}
        for state in states:
            status = state.get('status')
            if status is None:
                continue
            counts[status] = counts.get(status, 0) + 1
            if status == VERIFIED and state.get('registry', {}).get(
                'registered'
            ):
                recognized.append(
                    {
                        'item_id': state['item_id'],
                        'destination': state.get('destination'),
                        'site': state.get('registry', {}).get('site'),
                        'version': state.get('registry', {}).get('version'),
                    }
                )
            else:
                exceptions.setdefault(status, []).append(state['item_id'])
        report = {
            'report': 'migration-new',
            'version': STATE_VERSION,
            'batch_id': self.batch_id,
            'generated_at': now_iso(),
            'registry_pairs': [
                {'site': site, 'version': version}
                for site, version in self.registry.pairs()
            ],
            'total': sum(counts.values()),
            'counts': counts,
            'recognized': recognized,
            'exceptions': exceptions,
            'items': [
                {
                    'item_id': state.get('item_id'),
                    'status': state.get('status'),
                    'reasons': state.get('reasons', []),
                    'destination': state.get('destination'),
                    'registry': state.get('registry'),
                    'copy_path': state.get('copy_path'),
                    'metadata_reads': state.get('metadata_reads', 0),
                }
                for state in sorted(
                    states, key=lambda record: record.get('item_id', '')
                )
                if state.get('status') is not None
            ],
        }
        return self.store.write_report(NEW_REPORT_FILENAME, report)

    def build_legacy_report(self, *, refresh: bool = True) -> dict[str, Any]:
        """Build the old-style report from common attributes and tags.

        The legacy report knows nothing about the registry or annotations;
        it reads ``HeadObject`` common attributes and ``GetObjectTagging``
        for every batch destination.
        """
        client = self.client
        records: list[dict[str, Any]] = []
        for item in self._plan_items or [
            canonicalize_item(
                {
                    'id': state['item_id'],
                    'source_bucket': state['source']['Bucket'],
                    'source_key': state['source']['Key'],
                    'dest_bucket': state['destination']['Bucket'],
                    'dest_key': state['destination']['Key'],
                }
            )
            for state in self._states.values()
        ]:
            entry: dict[str, Any] = {
                'item_id': item['id'],
                'bucket': item['dest_bucket'],
                'key': item['dest_key'],
            }
            if client is not None and refresh:
                head = client.head_object(
                    Bucket=item['dest_bucket'], Key=item['dest_key']
                )
                tagging = client.get_object_tagging(
                    Bucket=item['dest_bucket'], Key=item['dest_key']
                )
                entry['common_attributes'] = {
                    key: value
                    for key, value in head.items()
                    if key
                    in (
                        'ContentLength',
                        'ETag',
                        'ContentType',
                        'ContentDisposition',
                        'ContentEncoding',
                        'ContentLanguage',
                        'CacheControl',
                        'Expires',
                        'Metadata',
                    )
                }
                entry['tags'] = normalize_tag_set(tagging.get('TagSet', []))
            else:
                state = self._states.get(item['id']) or {}
                observed = state.get('observed') or {}
                entry['common_attributes'] = observed.get('head', {})
                entry['tags'] = observed.get('tags', {})
            records.append(entry)
        report = {
            'report': 'legacy-attributes-and-tags',
            'version': STATE_VERSION,
            'batch_id': self.batch_id,
            'generated_at': now_iso(),
            'items': records,
        }
        self.store.write_report(LEGACY_REPORT_FILENAME, report)
        return report


def migrate_batch(
    state_dir: str | os.PathLike[str],
    items: Iterable[dict[str, Any]],
    *,
    client: Any = None,
    manager: TransferManager | None = None,
    registry: SiteRegistry | dict[str, Any] | None = None,
    **kwargs: Any,
) -> tuple[MigrationBatch, BatchRunResult]:
    """Create and run a migration batch in one call."""
    batch = MigrationBatch.create(
        state_dir,
        items,
        client=client,
        manager=manager,
        registry=registry,
        **kwargs,
    )
    result = batch.run()
    return batch, result


def resume_batch(
    state_dir: str | os.PathLike[str],
    *,
    client: Any = None,
    manager: TransferManager | None = None,
    **kwargs: Any,
) -> tuple[MigrationBatch, BatchRunResult]:
    """Re-open a persisted batch and resume it (real restart)."""
    batch = MigrationBatch.open(
        state_dir, client=client, manager=manager, **kwargs
    )
    result = batch.resume()
    return batch, result


# Descriptive aliases for callers that prefer the runner naming.
MigrationRunner = MigrationBatch
MigrationRegistry = SiteRegistry

__all__ = [
    'ANNOTATIONS_MANIFEST_FILENAME',
    'BATCH_FILENAME',
    'BatchRunResult',
    'CheckpointStore',
    'CONTENT_MISMATCH',
    'COPY_FAILED',
    'DEFAULT_BATCH_TAG_KEY',
    'DEFAULT_METADATA',
    'DEFAULT_SITE_TAG_KEY',
    'DEFAULT_VERSION_TAG_KEY',
    'FAILED',
    'ItemResult',
    'LEGACY_REPORT_FILENAME',
    'MigrationBatch',
    'MigrationError',
    'MigrationRegistry',
    'MigrationRunner',
    'MigrationStateError',
    'NEW_REPORT_FILENAME',
    'OLD_RECORD_INCOMPLETE',
    'PENDING_METADATA',
    'PENDING_REVIEW',
    'REGISTRATION_ANNOTATION_NAME',
    'REGISTRY_FILENAME',
    'RegistryError',
    'SiteRegistry',
    'TERMINAL_STATUSES',
    'VERIFIED',
    'DUAL_WRITE_MISMATCH',
    'canonicalize_item',
    'classify_verification',
    'coerce_annotation_payload',
    'load_annotations_manifest',
    'load_tags_manifest',
    'migrate_batch',
    'normalize_annotations',
    'normalize_tag_set',
    'now_iso',
    'read_json_file',
    'read_jsonl_file',
    'resume_batch',
    'write_annotations_manifest',
    'write_tags_manifest',
]
