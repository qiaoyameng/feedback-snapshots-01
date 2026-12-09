"""Normalized change-event model and identity rules for the fact table.

The fact table consumes MongoDB change-stream documents (or scripted
stand-ins shaped exactly like them).  Two identity layers are kept separate:

* ``origin_key`` identifies the *underlying source occurrence*.  The same
  original change delivered by two overlapping watchers (for example a
  collection watch that followed a rename and a database watch) yields the
  same ``origin_key`` and is confirmed once.
* ``fact_key`` scopes that occurrence by its *source generation*.  Two
  generations that reuse the same collection name and produce byte-identical
  records therefore get different ``fact_key`` values and remain two facts.

Content equality is never used as the identity key: identical payloads from
different generations are distinct facts.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

BUSINESS_KINDS = frozenset({"insert", "update", "replace", "delete"})
CONTROL_KINDS = frozenset(
    {
        "rename",
        "invalidate",
        "drop",
        "dropdatabase",
        "create",
        "createindexes",
        "dropindexes",
        "shardcollection",
        "refinecollectionshardkey",
        "reshardcollection",
    }
)

RENAME = "rename"
INVALIDATE = "invalidate"


def _json_default(obj: Any) -> Any:
    if isinstance(obj, bytes):
        return {"$bytes": obj.hex()}
    if isinstance(obj, (set, tuple)):
        return list(obj)
    if hasattr(obj, "isoformat"):
        try:
            return obj.isoformat()
        except Exception:  # pragma: no cover - defensive
            return str(obj)
    if hasattr(obj, "to_dict"):
        try:
            return obj.to_dict()
        except Exception:
            return str(obj)
    return str(obj)


def canonical_json(value: Any) -> str:
    """Deterministic JSON encoding used for fingerprints and persisted payloads."""
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=_json_default,
    )


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def token_data(token: Mapping[str, Any] | None) -> str | None:
    """Return the opaque ``_data`` payload of a change-stream resume token."""
    if not isinstance(token, Mapping):
        return None
    data = token.get("_data")
    if isinstance(data, bytes):
        return data.hex()
    if data is None:
        return None
    return str(data)


def build_token(seq: int) -> dict[str, str]:
    """Build the scripted resume token used by the in-memory source log."""
    return {"_data": f"resume-{int(seq):012d}"}


def token_seq(token: Mapping[str, Any] | None) -> int | None:
    """Extract the monotonic sequence from a scripted ``resume-<n>`` token."""
    data = token_data(token)
    if data is None or not data.startswith("resume-"):
        return None
    try:
        return int(data.split("-", 1)[1])
    except (ValueError, IndexError):
        return None


def cluster_time_key(cluster_time: Any) -> tuple[Any, ...] | None:
    """Normalize a BSON ``Timestamp`` or mapping ``clusterTime`` to a tuple."""
    if cluster_time is None:
        return None
    time_value = getattr(cluster_time, "time", None)
    inc_value = getattr(cluster_time, "inc", None)
    if time_value is not None and inc_value is not None:
        return (int(time_value), int(inc_value))
    if isinstance(cluster_time, Mapping):
        time_value = cluster_time.get("T", cluster_time.get("time"))
        inc_value = cluster_time.get("I", cluster_time.get("inc", 0))
        if time_value is not None:
            return (int(time_value), int(inc_value or 0))
    return (str(cluster_time),)


@dataclass
class ChangeEvent:
    """A normalized change-stream event.

    Use :meth:`from_raw` to accept a raw MongoDB change document or a scripted
    event with the same shape.  Extra simulation fields (``seq``,
    ``origin_id``, ``_audience``) are understood but never required.
    """

    kind: str
    token: Mapping[str, Any] | None = None
    db: str | None = None
    coll: str | None = None
    to_db: str | None = None
    to_coll: str | None = None
    document_key: Mapping[str, Any] | None = None
    full_document: Any = None
    cluster_time: Any = None
    wall_time: Any = None
    origin_id: str | None = None
    seq: int | None = None
    watcher_id: str | None = None
    audience: tuple[str, ...] = ()
    raw: Mapping[str, Any] | None = field(default=None, repr=False)

    @classmethod
    def from_raw(
        cls, raw: ChangeEvent | Mapping[str, Any], watcher_id: str | None = None
    ) -> ChangeEvent:
        if isinstance(raw, ChangeEvent):
            if watcher_id is not None:
                raw.watcher_id = watcher_id
            return raw
        if not isinstance(raw, Mapping):
            raise TypeError(f"ChangeEvent expects a mapping or ChangeEvent, got {type(raw)!r}")

        namespace = raw.get("ns")
        namespace = namespace if isinstance(namespace, Mapping) else {}
        destination = raw.get("to")
        destination = destination if isinstance(destination, Mapping) else {}

        token = raw.get("_id")
        token = token if isinstance(token, Mapping) else None

        seq = raw.get("seq", raw.get("_seq"))
        if seq is None:
            seq = token_seq(token)
        else:
            seq = int(seq)

        origin_id = raw.get(
            "origin_id",
            raw.get("originId", raw.get("change_id", raw.get("changeId", raw.get("event_id")))),
        )

        audience = raw.get("_audience", raw.get("audience"))
        if isinstance(audience, str):
            audience = (audience,)
        elif isinstance(audience, (list, tuple)):
            audience = tuple(str(item) for item in audience)
        else:
            audience = ()

        document_key = raw.get("documentKey")
        document_key = document_key if isinstance(document_key, Mapping) else None

        kind = str(raw.get("operationType") or raw.get("kind") or "other").lower()

        return cls(
            kind=kind,
            token=token,
            db=namespace.get("db") if isinstance(namespace.get("db"), str) else None,
            coll=namespace.get("coll") if isinstance(namespace.get("coll"), str) else None,
            to_db=destination.get("db") if isinstance(destination.get("db"), str) else None,
            to_coll=destination.get("coll") if isinstance(destination.get("coll"), str) else None,
            document_key=document_key,
            full_document=raw.get("fullDocument", raw.get("doc")),
            cluster_time=raw.get("clusterTime"),
            wall_time=raw.get("wallTime"),
            origin_id=str(origin_id) if origin_id is not None else None,
            seq=seq,
            watcher_id=watcher_id or raw.get("_watcher_id"),
            audience=audience,
            raw=dict(raw),
        )

    @property
    def is_business(self) -> bool:
        return self.kind in BUSINESS_KINDS

    @property
    def is_control(self) -> bool:
        return self.kind in CONTROL_KINDS

    @property
    def is_rename(self) -> bool:
        return self.kind == RENAME

    @property
    def is_invalidate(self) -> bool:
        return self.kind == INVALIDATE

    def occurrence_identity(self) -> str:
        """Canonical identity of the underlying occurrence (stream-independent)."""
        return origin_key_for(self)


def origin_key_for(event: ChangeEvent) -> str:
    """Return the stream-independent identity of one source occurrence.

    Precedence: explicit source origin id, then the oplog position tuple
    (cluster time / sequence + operation + namespace + document key), then the
    resume token, then a hash of the raw document.  Payload content is never
    part of the key.
    """
    if event.origin_id is not None:
        return "oid:" + event.origin_id

    position_parts: list[Any] = ["v1", event.kind]
    position_parts.append(event.db or "")
    position_parts.append(event.coll or "")
    time_key = cluster_time_key(event.cluster_time)
    if time_key is not None:
        position_parts.append("ct")
        position_parts.append(time_key)
    if event.seq is not None:
        position_parts.append("seq")
        position_parts.append(int(event.seq))
    if event.document_key is not None:
        position_parts.append("dk")
        position_parts.append(canonical_json(event.document_key))

    has_position = time_key is not None or event.seq is not None or event.document_key is not None
    if has_position:
        return "op:" + sha256_hex(canonical_json(position_parts))[:24]

    token_data_value = token_data(event.token)
    if token_data_value:
        return "tok:" + sha256_hex(token_data_value)[:24]

    if event.raw is not None:
        return "raw:" + sha256_hex(canonical_json(event.raw))[:24]

    return "anon:" + uuid.uuid4().hex


def fact_key_for(lineage_id: str, generation_id: str, origin_key: str) -> str:
    """Globally unique fact key, scoped by source lineage and generation."""
    return "fact:" + sha256_hex(f"{lineage_id}\x1f{generation_id}\x1f{origin_key}")
