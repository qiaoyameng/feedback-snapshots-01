"""Replayable archive support for feed entries.

The archive layer treats feed responses as observations and supplier
receipts as signed assertions.  It intentionally keeps observations that
lack a signed identity crosswalk separate, even when their public links
are identical.

Feed entries opt in to archival metadata with the
``urn:feedparser:archive:1`` namespace (conventionally bound to the
``fparchive`` prefix)::

    <fparchive:revision>2</fparchive:revision>
    <fparchive:generation>1</fparchive:generation>
    <fparchive:digest>...</fparchive:digest>

Receipts are dictionaries with ``supplier``, ``receipt_id``, ``kind``,
``payload``, and ``signature`` keys.  ``kind`` is one of ``identity``,
``retraction``, or ``publication``.
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import typing

from . import api


ARCHIVE_NAMESPACE = "urn:feedparser:archive:1"

_UTC = datetime.timezone.utc


def _canonical(value: typing.Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(value: typing.Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _normalise_key(key: bytes | str) -> bytes:
    if isinstance(key, bytes):
        return key
    return key.encode("utf-8")


def _receipt_body(receipt: dict[str, typing.Any]) -> dict[str, typing.Any]:
    return {
        "supplier": receipt.get("supplier"),
        "receipt_id": receipt.get("receipt_id"),
        "kind": receipt.get("kind"),
        "payload": receipt.get("payload"),
    }


def sign_receipt(
    receipt: dict[str, typing.Any], supplier_key: bytes | str
) -> dict[str, typing.Any]:
    """Return a copy of *receipt* with a valid HMAC-SHA256 signature."""

    signed = dict(receipt)
    signed["signature"] = hmac.new(
        _normalise_key(supplier_key),
        _canonical(_receipt_body(signed)).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return signed


def _parse_int(value: typing.Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _parse_datetime(value: typing.Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, tuple) and len(value) >= 6:
        return datetime.datetime(*value[:6], tzinfo=_UTC).isoformat()
    text = str(value).strip()
    if not text:
        return None
    candidate = text.replace("Z", "+00:00")
    try:
        parsed = datetime.datetime.fromisoformat(candidate)
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_UTC)
    return parsed.astimezone(_UTC).isoformat()


def _entry_content(entry: dict[str, typing.Any]) -> str | None:
    content = dict.get(entry, "content")
    if isinstance(content, list) and content:
        value = content[0].get("value")
        if value is not None:
            return str(value)
    summary = dict.get(entry, "summary")
    if summary is not None:
        return str(summary)
    return None


def _entry_digest(
    entry: dict[str, typing.Any],
    content: str | None,
    prefixes: list[str],
) -> str | None:
    explicit = _archive_field(entry, prefixes, "digest")
    if explicit is not None and str(explicit).strip():
        return str(explicit).strip()
    title = dict.get(entry, "title")
    if title is None and content is None:
        return None
    return _hash({"title": title, "content": content})


def _entry_source(version: str | None) -> str:
    version = version or ""
    if version.startswith("atom"):
        return "atom"
    if version.startswith("rss") or version.startswith("rdf"):
        return "rss"
    if version.startswith("json"):
        return "json"
    return "feed"


def _published_values(entry: dict[str, typing.Any]) -> tuple[str | None, str | None]:
    parsed = dict.get(entry, "published_parsed") or dict.get(entry, "updated_parsed")
    raw = dict.get(entry, "published") or dict.get(entry, "updated")
    iso = _parse_datetime(parsed) or _parse_datetime(raw)
    return iso, (str(raw) if raw is not None else None)


def _archive_prefixes(namespaces: dict[str, str] | None) -> list[str]:
    prefixes = ["fparchive"]
    for prefix, uri in (namespaces or {}).items():
        if uri == ARCHIVE_NAMESPACE and prefix not in prefixes:
            prefixes.append(prefix)
    return prefixes


def _archive_field(
    entry: dict[str, typing.Any],
    prefixes: list[str],
    name: str,
) -> typing.Any:
    for prefix in prefixes:
        value = entry.get(f"{prefix}_{name}")
        if value is not None:
            return value
    return None


class Archive:
    """An append-only, replayable archive of feed observations and receipts."""

    def __init__(
        self,
        supplier_keys: dict[str, bytes | str] | None = None,
        *,
        verify_signatures: bool = True,
    ):
        self.supplier_keys = supplier_keys or {}
        self.verify_signatures = verify_signatures
        self._observations: dict[str, dict[str, typing.Any]] = {}
        self._receipts: dict[str, dict[str, typing.Any]] = {}
        self._rejected: list[dict[str, typing.Any]] = []
        self._feed_errors: list[dict[str, typing.Any]] = []
        self._log: list[dict[str, typing.Any]] = []

    # ------------------------------------------------------------------
    # Ingestion
    # ------------------------------------------------------------------

    def record_feed(
        self,
        data: typing.Any,
        *,
        origin: str | None = None,
        response_headers: dict[str, str] | None = None,
    ) -> list[str]:
        """Parse and record a raw feed response.

        Returns the observation keys that were newly recorded.  Replaying
        the same page again is a no-op.
        """

        if hasattr(data, "read"):
            data = data.read()
        headers = dict(response_headers or {})

        result = api.parse(
            data,
            response_headers=headers,
            resolve_relative_uris=False,
        )
        self._log.append(
            {
                "type": "feed",
                "data": data,
                "origin": origin,
                "response_headers": response_headers,
            }
        )

        if result.get("bozo"):
            self._feed_errors.append(
                {
                    "origin": origin,
                    "kind": "feed_parse_error",
                    "reason": str(result.get("bozo_exception")),
                }
            )

        version = result.get("version")
        prefixes = _archive_prefixes(result.get("namespaces"))
        new_keys = []
        for entry in result.get("entries", []):
            observation = self._observation_from_entry(entry, version, origin, prefixes)
            if observation["key"] in self._observations:
                continue
            self._observations[observation["key"]] = observation
            new_keys.append(observation["key"])
        return new_keys

    def _observation_from_entry(
        self,
        entry: dict[str, typing.Any],
        version: str | None,
        origin: str | None,
        prefixes: list[str],
    ) -> dict[str, typing.Any]:
        source = _entry_source(version)
        source_id_value = dict.get(entry, "id")
        source_id = None if source_id_value is None else str(source_id_value).strip()
        source_id = source_id or None
        link_value = dict.get(entry, "link")
        link = None if link_value is None else str(link_value)
        title_value = dict.get(entry, "title")
        title = None if title_value is None else str(title_value)
        content = _entry_content(entry)
        digest = _entry_digest(entry, content, prefixes)
        generation = _parse_int(_archive_field(entry, prefixes, "generation"))
        revision = _parse_int(_archive_field(entry, prefixes, "revision"))
        published, published_raw = _published_values(entry)

        identity = {
            "source": source,
            "source_id": source_id,
            "link": link,
            "title": title,
            "content": content,
            "digest": digest,
            "generation": generation,
            "revision": revision,
            "published": published,
            "published_raw": published_raw,
            "origin": origin,
            "feed_version": version,
        }
        return {
            "key": "observation:" + _hash(identity),
            **identity,
        }

    def record_receipt(self, receipt: dict[str, typing.Any] | str) -> bool:
        """Verify and record a supplier-signed receipt.

        Invalid receipts are retained as evidence-insufficient items and
        never affect the projected archive.
        """

        if isinstance(receipt, str):
            receipt = json.loads(receipt)
        if not isinstance(receipt, dict):
            raise TypeError("receipt must be a mapping")

        supplier = receipt.get("supplier")
        key = self.supplier_keys.get(str(supplier)) if supplier else None
        reason = None
        if self.verify_signatures and key is None:
            reason = "unknown_supplier"
        elif self.verify_signatures:
            expected = sign_receipt(receipt, key)
            if not hmac.compare_digest(
                str(receipt.get("signature", "")), expected["signature"]
            ):
                reason = "bad_signature"
        if reason:
            self._rejected.append(
                {
                    "kind": "rejected_receipt",
                    "receipt_id": receipt.get("receipt_id"),
                    "supplier": supplier,
                    "reason": reason,
                }
            )
            return False

        kind = receipt.get("kind")
        payload = receipt.get("payload")
        if kind not in {"identity", "retraction", "publication"}:
            self._rejected.append(
                {
                    "kind": "rejected_receipt",
                    "receipt_id": receipt.get("receipt_id"),
                    "supplier": supplier,
                    "reason": "unknown_receipt_kind",
                }
            )
            return False
        if not isinstance(payload, dict):
            self._rejected.append(
                {
                    "kind": "rejected_receipt",
                    "receipt_id": receipt.get("receipt_id"),
                    "supplier": supplier,
                    "reason": "missing_payload",
                }
            )
            return False

        event_key, event_identity = self._receipt_identity(kind, payload)
        existing = self._receipts.get(event_key)
        if existing is not None:
            if existing["identity"] != event_identity:
                self._rejected.append(
                    {
                        "kind": "receipt_conflict",
                        "receipt_id": receipt.get("receipt_id"),
                        "event_key": event_key,
                        "reason": "same event has different content",
                    }
                )
                return False
            existing.setdefault("receipt_ids", [])
            receipt_id = receipt.get("receipt_id")
            if receipt_id not in existing["receipt_ids"]:
                existing["receipt_ids"].append(receipt_id)
            return True

        self._receipts[event_key] = {
            "event_key": event_key,
            "kind": kind,
            "identity": event_identity,
            "receipt": receipt,
            "receipt_ids": [receipt.get("receipt_id")],
        }
        self._log.append({"type": "receipt", "receipt": receipt})
        return True

    @staticmethod
    def _receipt_identity(
        kind: str, payload: dict[str, typing.Any]
    ) -> tuple[str, dict[str, typing.Any]]:
        if kind == "identity":
            members = sorted(
                (
                    {"source": str(member.get("source")), "id": str(member.get("id"))}
                    for member in payload.get("members", [])
                ),
                key=lambda member: (member["source"], member["id"]),
            )
            identity = {"work_id": payload.get("work_id"), "members": members}
            key = "identity:" + str(
                payload.get("assertion_id") or _hash(identity)
            )
            return key, identity
        if kind == "retraction":
            identity = {
                "work_id": payload.get("work_id"),
                "target": payload.get("target"),
                "event_id": payload.get("event_id"),
                "reason": payload.get("reason"),
            }
            return "retraction:" + str(payload.get("event_id")), identity
        identity = {
            "work_id": payload.get("work_id"),
            "source": payload.get("source"),
            "id": payload.get("id"),
            "generation": _parse_int(payload.get("generation")),
            "revision": _parse_int(payload.get("revision")),
            "published": _parse_datetime(payload.get("published")),
            "digest": payload.get("digest"),
            "link": payload.get("link"),
            "supersedes_retraction": payload.get("supersedes_retraction"),
            "publication_id": payload.get("publication_id"),
        }
        key = "publication:" + str(
            payload.get("publication_id") or _hash(identity)
        )
        return key, identity

    def log(self) -> list[dict[str, typing.Any]]:
        """Return the append-only ingestion log, suitable for :meth:`replay`."""

        return list(self._log)

    @classmethod
    def replay(
        cls,
        log: typing.Iterable[dict[str, typing.Any]],
        supplier_keys: dict[str, bytes | str] | None = None,
        *,
        verify_signatures: bool = True,
    ) -> Archive:
        """Build an archive from a previously exported ingestion log."""

        archive = cls(supplier_keys, verify_signatures=verify_signatures)
        for item in log:
            if item.get("type") == "feed":
                archive.record_feed(
                    item["data"],
                    origin=item.get("origin"),
                    response_headers=item.get("response_headers"),
                )
            elif item.get("type") == "receipt":
                archive.record_receipt(item["receipt"])
            else:
                raise ValueError(f"unknown log entry type: {item.get('type')!r}")
        return archive

    # ------------------------------------------------------------------
    # Projection
    # ------------------------------------------------------------------

    def snapshot(self) -> dict[str, typing.Any]:
        """Project current state from all recorded evidence."""

        identity_map, identity_conflicts = self._identity_map()
        work_observations: dict[str, list[dict[str, typing.Any]]] = {}
        unresolved: list[dict[str, typing.Any]] = []
        for key in sorted(self._observations):
            observation = self._observations[key]
            member = (observation["source"], observation["source_id"])
            if observation["source_id"] is None:
                work_id = "source:" + observation["key"]
                unresolved.append(
                    {
                        "kind": "observation",
                        "work_id": work_id,
                        "reason": "missing_source_id",
                        "link": observation["link"],
                        "origin": observation["origin"],
                    }
                )
            elif member in identity_map:
                work_id = identity_map[member]
            else:
                work_id = f"source:{observation['source']}:{observation['source_id']}"
            work_observations.setdefault(work_id, []).append(observation)

        revision_records, revision_conflicts = self._revisions(work_observations)
        unresolved.extend(revision_conflicts)

        retractions = self._retractions(revision_records, identity_map)

        works = self._works(
            work_observations,
            revision_records,
            retractions,
        )

        unresolved.extend(identity_conflicts)
        unresolved.extend(self._rejected)
        unresolved.extend(self._feed_errors)
        unresolved.extend(self._unresolved_provisional(works, identity_map))
        unresolved.extend(
            item
            for item in retractions
            if item["status"] in {"pending_identity", "unmatched"}
        )

        current = []
        revisions_out = []
        for work in works:
            if work["state"] in {"active", "retracted"}:
                if work["current"] is not None:
                    current.append(
                        {
                            "work_id": work["work_id"],
                            "link": work["current"]["link"],
                            "generation": work["current"]["generation"],
                            "revision": work["current"]["revision"],
                            "published": work["current"]["published"],
                            "title": work["current"]["title"],
                            "content_digest": work["current"]["digest"],
                            "source_ids": work["current"]["source_ids"],
                        }
                    )
            revisions_out.extend(work["revisions"])

        return {
            "current": current,
            "revisions": revisions_out,
            "unresolved": _sorted_unresolved(unresolved),
            "retractions": retractions,
            "works": works,
        }

    def _identity_map(
        self,
    ) -> tuple[dict[tuple[str, str], str], list[dict[str, typing.Any]]]:
        mappings: dict[tuple[str, str], set[str]] = {}
        conflicts: list[dict[str, typing.Any]] = []
        for event_key in sorted(self._receipts):
            record = self._receipts[event_key]
            payload = record["receipt"].get("payload", {})
            if record["kind"] == "identity":
                work_id = payload.get("work_id")
                if not work_id:
                    continue
                for member in payload.get("members", []):
                    source = str(member.get("source"))
                    member_id = str(member.get("id"))
                    mappings.setdefault((source, member_id), set()).add(str(work_id))
            elif record["kind"] == "publication":
                work_id = payload.get("work_id")
                source = payload.get("source")
                member_id = payload.get("id")
                if work_id and source and member_id:
                    mappings.setdefault((str(source), str(member_id)), set()).add(
                        str(work_id)
                    )

        resolved: dict[tuple[str, str], str] = {}
        for member in sorted(mappings):
            work_ids = mappings[member]
            if len(work_ids) == 1:
                resolved[member] = next(iter(work_ids))
            else:
                conflicts.append(
                    {
                        "kind": "identity",
                        "source": member[0],
                        "source_id": member[1],
                        "reason": "conflicting_signed_identities",
                        "work_ids": sorted(work_ids),
                    }
                )
        return resolved, conflicts

    def _revisions(
        self,
        work_observations: dict[str, list[dict[str, typing.Any]]],
    ) -> tuple[list[dict[str, typing.Any]], list[dict[str, typing.Any]]]:
        revisions: dict[tuple[str, int, int, str], dict[str, typing.Any]] = {}
        unresolved: list[dict[str, typing.Any]] = []

        for work_id in sorted(work_observations):
            for observation in sorted(
                work_observations[work_id],
                key=lambda item: item["key"],
            ):
                generation = observation["generation"]
                revision = observation["revision"]
                digest = observation["digest"]
                if generation is None or revision is None or not digest:
                    unresolved.append(
                        {
                            "kind": "observation",
                            "work_id": work_id,
                            "reason": "missing_revision_metadata",
                            "source": observation["source"],
                            "source_id": observation["source_id"],
                            "link": observation["link"],
                            "origin": observation["origin"],
                        }
                    )
                    continue
                record_key = (work_id, generation, revision, digest)
                record = revisions.get(record_key)
                if record is None:
                    record = {
                        "work_id": work_id,
                        "generation": generation,
                        "revision": revision,
                        "digest": digest,
                        "published": observation["published"],
                        "published_raw": observation["published_raw"],
                        "title": observation["title"],
                        "content": observation["content"],
                        "sources": [],
                        "confirmed_by": [],
                        "supersedes_retraction": [],
                        "status": "observed",
                        "retraction_status": None,
                        "signed_only": False,
                    }
                    revisions[record_key] = record
                source_entry = {
                    "source": observation["source"],
                    "source_id": observation["source_id"],
                    "origin": observation["origin"],
                    "link": observation["link"],
                }
                if source_entry not in record["sources"]:
                    record["sources"].append(source_entry)

        for event_key in sorted(self._receipts):
            record = self._receipts[event_key]
            if record["kind"] != "publication":
                continue
            payload = record["receipt"].get("payload", {})
            work_id = str(payload.get("work_id") or "")
            generation = _parse_int(payload.get("generation"))
            revision = _parse_int(payload.get("revision"))
            digest = payload.get("digest")
            published = _parse_datetime(payload.get("published"))
            if not (work_id and generation is not None and revision is not None):
                unresolved.append(
                    {
                        "kind": "publication_receipt",
                        "receipt_id": record["receipt"].get("receipt_id"),
                        "reason": "missing_publication_metadata",
                    }
                )
                continue

            matches = [
                candidate
                for candidate in revisions.values()
                if candidate["work_id"] == work_id
                and candidate["generation"] == generation
                and candidate["revision"] == revision
                and (digest is None or candidate["digest"] == digest)
                and (
                    published is None
                    or candidate["published"] is None
                    or candidate["published"] == published
                )
            ]
            if matches:
                for candidate in matches:
                    if record["event_key"] not in candidate["confirmed_by"]:
                        candidate["confirmed_by"].append(record["event_key"])
                    supersedes = payload.get("supersedes_retraction")
                    if (
                        supersedes
                        and supersedes not in candidate["supersedes_retraction"]
                    ):
                        candidate["supersedes_retraction"].append(supersedes)
                continue

            record_key = (work_id, generation, revision, str(digest))
            if record_key in revisions:
                continue
            published = _parse_datetime(payload.get("published"))
            revisions[record_key] = {
                "work_id": work_id,
                "generation": generation,
                "revision": revision,
                "digest": str(digest) if digest is not None else None,
                "published": published,
                "published_raw": payload.get("published"),
                "title": payload.get("title"),
                "content": payload.get("content"),
                "sources": [
                    {
                        "source": payload.get("source"),
                        "source_id": payload.get("id"),
                        "origin": payload.get("origin"),
                        "link": payload.get("link"),
                    }
                ],
                "confirmed_by": [record["event_key"]],
                "supersedes_retraction": (
                    [payload["supersedes_retraction"]]
                    if payload.get("supersedes_retraction")
                    else []
                ),
                "status": "observed",
                "retraction_status": None,
                "signed_only": payload.get("content") is None,
            }

        # Same generation and revision number with different content is a
        # conflict; both pages remain visible.
        grouped: dict[tuple[str, int, int], list[dict[str, typing.Any]]] = {}
        for record in revisions.values():
            grouped.setdefault(
                (record["work_id"], record["generation"], record["revision"]), []
            ).append(record)
        for group_key in sorted(grouped):
            group = grouped[group_key]
            if len({record["digest"] for record in group}) > 1:
                for record in group:
                    unresolved.append(
                        {
                            "kind": "revision",
                            "work_id": record["work_id"],
                            "generation": record["generation"],
                            "revision": record["revision"],
                            "digest": record["digest"],
                            "reason": "conflicting_revision_content",
                        }
                    )

        return sorted(
            revisions.values(),
            key=lambda record: (
                record["work_id"],
                record["generation"],
                record["revision"],
                record["published"] or "",
                record["digest"],
            ),
        ), unresolved

    def _retractions(
        self,
        revisions: list[dict[str, typing.Any]],
        identity_map: dict[tuple[str, str], str],
    ) -> list[dict[str, typing.Any]]:
        retractions = []
        available_work_ids = {record["work_id"] for record in revisions}
        for event_key in sorted(self._receipts):
            record = self._receipts[event_key]
            if record["kind"] != "retraction":
                continue
            payload = record["receipt"].get("payload", {})
            work_id = str(payload.get("work_id") or "")
            target = payload.get("target") or {}
            target_generation = _parse_int(target.get("generation"))
            target_revision = _parse_int(target.get("revision"))
            target_published = _parse_datetime(target.get("published"))
            matched = [
                candidate
                for candidate in revisions
                if candidate["work_id"] == work_id
                and target_revision is not None
                and candidate["revision"] == target_revision
                and (
                    target_generation is None
                    or candidate["generation"] == target_generation
                )
                and (
                    target_published is None
                    or candidate["published"] == target_published
                )
            ]

            superseders = []
            for pub_key in sorted(self._receipts):
                pub_record = self._receipts[pub_key]
                if pub_record["kind"] != "publication":
                    continue
                pub_payload = pub_record["receipt"].get("payload", {})
                if (
                    pub_payload.get("supersedes_retraction")
                    == payload.get("event_id")
                    and str(pub_payload.get("work_id") or "") == work_id
                ):
                    pub_generation = _parse_int(pub_payload.get("generation"))
                    if (
                        target_generation is not None
                        and pub_generation is not None
                        and pub_generation > target_generation
                    ):
                        superseders.append(pub_key)

            status = "applied"
            if not matched:
                if work_id not in available_work_ids and (
                    work_id not in {value for value in identity_map.values()}
                ):
                    status = "pending_identity"
                else:
                    status = "unmatched"
            if superseders:
                status = "superseded"

            for candidate in matched:
                candidate["status"] = "retracted"
                candidate["retraction_status"] = status

            retractions.append(
                {
                    "kind": "retraction",
                    "event_id": payload.get("event_id"),
                    "event_key": event_key,
                    "receipt_id": record["receipt"].get("receipt_id"),
                    "receipt_ids": sorted(
                        str(value) for value in record.get("receipt_ids", [])
                    ),
                    "work_id": work_id,
                    "target": {
                        "generation": target_generation,
                        "revision": target_revision,
                        "published": target_published,
                    },
                    "status": status,
                    "superseded_by": sorted(superseders),
                }
            )
        return sorted(
            retractions,
            key=lambda item: (item["work_id"], str(item["event_id"])),
        )

    def _works(
        self,
        work_observations: dict[str, list[dict[str, typing.Any]]],
        revisions: list[dict[str, typing.Any]],
        retractions: list[dict[str, typing.Any]],
    ) -> list[dict[str, typing.Any]]:
        work_ids = sorted(
            set(work_observations)
            | {record["work_id"] for record in revisions}
        )
        retraction_by_work: dict[str, list[dict[str, typing.Any]]] = {}
        for retraction in retractions:
            retraction_by_work.setdefault(retraction["work_id"], []).append(retraction)

        works = []
        for work_id in work_ids:
            records = [record for record in revisions if record["work_id"] == work_id]
            if not records:
                works.append(
                    {
                        "work_id": work_id,
                        "state": "empty",
                        "current": None,
                        "revisions": [],
                        "retractions": retraction_by_work.get(work_id, []),
                    }
                )
                continue

            withdrawn_generations = {
                retraction["target"]["generation"]
                for retraction in retraction_by_work.get(work_id, [])
                if retraction["status"] in {"applied", "superseded"}
                and retraction["target"]["generation"] is not None
                and any(
                    record["work_id"] == work_id
                    and record["generation"] == retraction["target"]["generation"]
                    and record["revision"] == retraction["target"]["revision"]
                    for record in records
                )
            }
            live_records = [
                record for record in records if record["status"] != "retracted"
            ]
            generations = {record["generation"] for record in live_records}
            active_generations = generations - withdrawn_generations
            generation = max(active_generations) if active_generations else None
            current = None
            state = "retracted" if records and generation is None else "active"
            if generation is not None:
                latest = max(
                    (
                        record
                        for record in live_records
                        if record["generation"] == generation
                    ),
                    key=lambda record: (
                        record["revision"],
                        record["published"] or "",
                        record["digest"] or "",
                    ),
                )
                sources = sorted(
                    latest["sources"],
                    key=lambda source: (
                        str(source["source"]),
                        str(source["source_id"]),
                    ),
                )
                current = {
                    "generation": latest["generation"],
                    "revision": latest["revision"],
                    "published": latest["published"],
                    "title": latest["title"],
                    "digest": latest["digest"],
                    "link": next(
                        (
                            source["link"]
                            for source in sources
                            if source.get("link")
                        ),
                        None,
                    ),
                    "source_ids": [
                        {
                            "source": source["source"],
                            "id": source["source_id"],
                        }
                        for source in sources
                    ],
                }

            revisions_out = []
            for record in sorted(
                records,
                key=lambda item: (
                    item["generation"],
                    item["revision"],
                    item["published"] or "",
                    item["digest"] or "",
                ),
            ):
                is_current = (
                    current is not None
                    and record["generation"] == current["generation"]
                    and record["revision"] == current["revision"]
                    and record["digest"] == current["digest"]
                )
                if record["status"] == "retracted":
                    status = "retracted"
                elif record["generation"] in withdrawn_generations:
                    status = "withdrawn"
                elif is_current:
                    status = "current"
                else:
                    status = "historic"
                revisions_out.append(
                    {
                        "work_id": record["work_id"],
                        "generation": record["generation"],
                        "revision": record["revision"],
                        "published": record["published"],
                        "content_digest": record["digest"],
                        "title": record["title"],
                        "sources": sorted(
                            record["sources"],
                            key=lambda source: (
                                str(source["source"]),
                                str(source["source_id"]),
                            ),
                        ),
                        "status": status,
                        "retraction_status": record["retraction_status"],
                        "confirmed_by": sorted(record["confirmed_by"]),
                        "supersedes_retraction": sorted(
                            record["supersedes_retraction"]
                        ),
                        "signed_only": record["signed_only"],
                    }
                )

            works.append(
                {
                    "work_id": work_id,
                    "state": state,
                    "current": current,
                    "revisions": revisions_out,
                    "retractions": retraction_by_work.get(work_id, []),
                }
            )
        return works

    def _unresolved_provisional(
        self,
        works: list[dict[str, typing.Any]],
        identity_map: dict[tuple[str, str], str],
    ) -> list[dict[str, typing.Any]]:
        unresolved = []
        for work in works:
            work_id = work["work_id"]
            revisions = work["revisions"]
            if not revisions:
                continue
            sources = {
                (source["source"], source["source_id"])
                for revision in revisions
                for source in revision["sources"]
            }
            if any(member in identity_map for member in sources):
                continue
            unresolved.append(
                {
                    "kind": "work",
                    "work_id": work_id,
                    "reason": "no_signed_identity",
                    "link": work["current"]["link"] if work["current"] else None,
                    "source_ids": sorted(
                        [
                            {"source": source, "id": source_id}
                            for source, source_id in sources
                        ],
                        key=lambda item: (
                            str(item["source"]),
                            str(item["id"]),
                        ),
                    ),
                }
            )
        return unresolved

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    def open(self, work_id: str) -> dict[str, typing.Any]:
        """Return one work's full history.

        Provisional works use ``source:<source>:<id>`` identifiers.
        Works resolved by a signed identity use the supplier's work id.
        """

        snapshot = self.snapshot()
        for work in snapshot["works"]:
            if work["work_id"] == work_id:
                return work
        raise KeyError(work_id)

    reopen = open

    def open_source(self, source: str, source_id: str) -> dict[str, typing.Any]:
        """Open a work by one of its source identifiers."""

        member = (source, source_id)
        identity_map, _ = self._identity_map()
        work_id = identity_map.get(member)
        if work_id is None:
            work_id = f"source:{source}:{source_id}"
        return self.open(work_id)

    def report(self) -> dict[str, typing.Any]:
        """Summarize the current entry, history, gaps, and retraction targets."""

        snapshot = self.snapshot()
        return {
            "current": snapshot["current"],
            "complete_revision_history": snapshot["revisions"],
            "insufficient_evidence": snapshot["unresolved"],
            "retraction_targets": [
                {
                    "event_id": item["event_id"],
                    "work_id": item["work_id"],
                    "target": item["target"],
                    "status": item["status"],
                    "superseded_by": item["superseded_by"],
                }
                for item in snapshot["retractions"]
            ],
        }


def replay(
    log: typing.Iterable[dict[str, typing.Any]],
    supplier_keys: dict[str, bytes | str] | None = None,
    *,
    verify_signatures: bool = True,
) -> Archive:
    """Build an archive from an exported ingestion log."""

    return Archive.replay(
        log,
        supplier_keys,
        verify_signatures=verify_signatures,
    )


def _sorted_unresolved(
    items: list[dict[str, typing.Any]]
) -> list[dict[str, typing.Any]]:
    def key(item: dict[str, typing.Any]) -> tuple[str, str, str]:
        return (
            str(item.get("kind")),
            str(item.get("work_id") or item.get("source_id") or ""),
            _canonical(item),
        )

    unique = {_canonical(item): item for item in items}
    return sorted(unique.values(), key=key)
