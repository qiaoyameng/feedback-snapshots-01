"""Bundle loading, normalization and event-sourced visibility states.

A bundle is a JSON manifest (or a JSON document itself) describing repositories,
whole-page/fragment sources (HTML files or inline markup), optional explicit
card/note records and change events.  Events mutate the visible status of
description candidates so reports can be rendered at different points in time
(``as_of``).
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from .extractor import extract_source

BUNDLE_SCHEMA = "stock-ref-bundle/v1"
REPORT_SCHEMA = "stock-ref-report/v1"

WITHDRAW_TYPES = {"withdraw", "withdraw_note", "withdraw_candidate", "retract", "retract_candidate"}
RESTORE_TYPES = {"restore", "restore_note", "restore_candidate", "reinstate"}
SET_STATUS_TYPES = {"set_status", "update_status"}


def load_bundle(source: Union[str, Path, Dict[str, Any]]) -> Dict[str, Any]:
    """Load a bundle from a manifest path, a directory containing ``bundle.json``, or a dict."""
    if isinstance(source, dict):
        return normalize_bundle(source, base_dir=Path.cwd())

    path = Path(source)
    if path.is_dir():
        manifest = path / "bundle.json"
        if not manifest.is_file():
            raise FileNotFoundError(f"目录 {path} 下缺少 bundle.json 清单")
        data = json.loads(manifest.read_text(encoding="utf-8"))
        return normalize_bundle(data, base_dir=path)

    data = json.loads(path.read_text(encoding="utf-8"))
    return normalize_bundle(data, base_dir=path.parent)


def normalize_bundle(data: Dict[str, Any], base_dir: Path) -> Dict[str, Any]:
    repos_raw = data.get("repos") or {}
    repos: Dict[str, Dict[str, str]] = {}
    for repo_id, repo_info in repos_raw.items():
        if isinstance(repo_info, str):
            repos[repo_id] = {"label": repo_info, "name": repo_info}
        else:
            repos[repo_id] = {
                "label": repo_info.get("label") or repo_id,
                "name": repo_info.get("name") or repo_info.get("label") or repo_id,
            }

    sources_meta: List[Dict[str, Any]] = []
    cards: List[Dict[str, Any]] = []
    notes: List[Dict[str, Any]] = []

    for index, source_desc in enumerate(data.get("sources") or []):
        source_id = source_desc["id"]
        repo_id = source_desc.get("repo") or next(iter(repos), "default")
        kind = source_desc.get("kind", "page")
        label = source_desc.get("label") or source_id
        if repo_id not in repos:
            repos[repo_id] = {"label": repo_id, "name": repo_id}

        markup = source_desc.get("html")
        if markup is None and source_desc.get("path"):
            markup = (base_dir / source_desc["path"]).read_text(encoding="utf-8")
        if markup is None:
            raise ValueError(f"来源 {source_id} 既没有内联 html 也没有可读取的 path")

        meta = {
            "id": source_id,
            "repo": repo_id,
            "kind": kind,
            "label": label,
            "order": source_desc.get("order", index + 1),
        }
        sources_meta.append(meta)
        extracted = extract_source(
            {"id": source_id, "repo": repo_id, "kind": kind, "label": label}, markup
        )
        for card in extracted["cards"]:
            card["_source_order"] = meta["order"]
            card["_doc_order"] = len(cards) + card.get("occurrence", 0)
            cards.append(card)
        for note in extracted["notes"]:
            note["_source_order"] = meta["order"]
            note["_doc_order"] = len(notes) + note.get("occurrence", 0)
            notes.append(note)

    for explicit_card in data.get("cards") or []:
        cards.append(_normalize_explicit_card(explicit_card, sources_meta, repos))
    for explicit_note in data.get("notes") or []:
        notes.append(_normalize_explicit_note(explicit_note, sources_meta, repos))

    if not sources_meta and (cards or notes):
        repo_id = next(iter(repos), "default")
        source_meta = {
            "id": "inline",
            "repo": repo_id,
            "kind": "page",
            "label": "内联整页",
            "order": 0,
        }
        sources_meta.append(source_meta)
        for record in cards + notes:
            record.setdefault("source_kind", "page")
            record.setdefault("source_id", "inline")
            record.setdefault("source_label", "内联整页")
            record.setdefault("origin_label", "整页")

    cards.sort(key=lambda item: (item.get("_source_order", 0), item.get("occurrence", 0), item.get("card_id", "")))
    notes.sort(key=lambda item: (item.get("_source_order", 0), item.get("occurrence", 0), item.get("candidate_id", "")))

    events = _normalize_events(data.get("events") or [])

    return {
        "schema": data.get("schema", BUNDLE_SCHEMA),
        "question_id": data.get("question_id"),
        "name": data.get("name", ""),
        "repos": repos,
        "sources": sources_meta,
        "cards": cards,
        "notes": notes,
        "events": events,
        "states": data.get("states") or {},
        "base_dir": str(base_dir),
    }


def _normalize_explicit_card(record: Dict[str, Any], sources: List[Dict[str, Any]],
                             repos: Dict[str, Dict[str, str]]) -> Dict[str, Any]:
    repo_id = record.get("repo") or (sources[0]["repo"] if sources else next(iter(repos), "default"))
    source_id = record.get("source_id") or (sources[0]["id"] if sources else "inline")
    source = next((item for item in sources if item["id"] == source_id), None)
    kind = record.get("source_kind") or (source["kind"] if source else "page")
    label = record.get("source_label") or (source["label"] if source else source_id)
    origin_label = record.get("origin_label") or ("整页" if kind == "page" else f"片段·{label}")
    card_id = record["card_id"]
    return {
        "card_id": card_id,
        "repo": repo_id,
        "source_kind": kind,
        "source_id": source_id,
        "source_label": label,
        "origin_label": origin_label,
        "name": record.get("name") or card_id,
        "card_text": record.get("card_text") or record.get("text") or "",
        "ref": record.get("ref") or record.get("data_stock_ref"),
        "face_stock": record.get("face_stock", record.get("stock")),
        "release_prepared": bool(record.get("release_prepared", False)),
        "occurrence": record.get("occurrence", 0),
        "attributes": record.get("attributes", {}),
        "location": record.get("location", {}),
        "_source_order": record.get("_source_order", source["order"] if source else 0),
        "_doc_order": record.get("_doc_order", 0),
        "_explicit": True,
    }


def _normalize_explicit_note(record: Dict[str, Any], sources: List[Dict[str, Any]],
                             repos: Dict[str, Dict[str, str]]) -> Dict[str, Any]:
    repo_id = record.get("repo") or (sources[0]["repo"] if sources else next(iter(repos), "default"))
    source_id = record.get("source_id") or (sources[0]["id"] if sources else "inline")
    source = next((item for item in sources if item["id"] == source_id), None)
    kind = record.get("source_kind") or (source["kind"] if source else "page")
    label = record.get("source_label") or (source["label"] if source else source_id)
    origin_label = record.get("origin_label") or ("整页" if kind == "page" else f"片段·{label}")
    note_id = record["note_id"]
    candidate_id = record.get("candidate_id") or f"{source_id}::{note_id}#1"
    status = record.get("status", "official")
    return {
        "candidate_id": candidate_id,
        "note_id": note_id,
        "repo": repo_id,
        "source_kind": kind,
        "source_id": source_id,
        "source_label": label,
        "origin_label": origin_label,
        "status": status,
        "formal": status == "official",
        "text": record.get("text", ""),
        "stock": record.get("stock"),
        "ref": record.get("ref") or record.get("data_stock_ref"),
        "occurrence": record.get("occurrence", 1),
        "attributes": record.get("attributes", {}),
        "location": record.get("location", {}),
        "_source_order": record.get("_source_order", source["order"] if source else 0),
        "_doc_order": record.get("_doc_order", 0),
        "_explicit": True,
    }


def _normalize_events(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    normalized = []
    for index, event in enumerate(events):
        item = dict(event)
        item.setdefault("seq", index + 1)
        normalized.append(item)
    normalized.sort(key=lambda item: item["seq"])
    return normalized


def select_events(bundle: Dict[str, Any], as_of: Optional[Union[str, int]]) -> List[Dict[str, Any]]:
    events = bundle["events"]
    if as_of is None or as_of in ("current", "latest", "now"):
        return list(events)
    if as_of in ("initial", "none", "baseline", "t0"):
        return []
    if isinstance(as_of, int) or (isinstance(as_of, str) and as_of.isdigit()):
        cutoff = int(as_of)
        return [event for event in events if event["seq"] <= cutoff]
    states = bundle.get("states") or {}
    if as_of in states:
        spec = states[as_of]
        wanted = spec.get("events", []) if isinstance(spec, dict) else spec
        wanted_seqs = set()
        wanted_ids = set()
        for token in wanted:
            if isinstance(token, int) or (isinstance(token, str) and token.isdigit()):
                wanted_seqs.add(int(token))
            else:
                wanted_ids.add(str(token))
        return [
            event for event in events
            if event["seq"] in wanted_seqs or event.get("id") in wanted_ids
        ]
    event_ids = {event.get("id") for event in events}
    if as_of in event_ids:
        return [event for event in events if event.get("id") == as_of]
    raise ValueError(f"未知的 as_of 状态 {as_of!r}；可用：current/initial 或 states 中的 {sorted(states)}")


def apply_event_to_notes(notes: List[Dict[str, Any]], event: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return notes with the event's status mutation applied (records are copied)."""
    updated = copy.deepcopy(notes)
    event_type = event.get("type", "")
    target_status = None
    if event_type in WITHDRAW_TYPES:
        target_status = "withdrawn"
    elif event_type in RESTORE_TYPES:
        target_status = "official"
    elif event_type in SET_STATUS_TYPES:
        target_status = event.get("status", "official")

    for note in updated:
        if event.get("repo") and note["repo"] != event["repo"]:
            continue
        if event.get("note_id") and note["note_id"] != event["note_id"]:
            continue
        candidate_id = event.get("candidate_id")
        if candidate_id and note["candidate_id"] != candidate_id:
            continue
        if target_status is not None:
            note["status"] = target_status
            note["formal"] = target_status == "official"
        elif event_type == "add_note":
            continue
    return updated


def build_state(bundle: Dict[str, Any], as_of: Optional[Union[str, int]] = None) -> Dict[str, Any]:
    """Build the visible registry at ``as_of`` by replaying selected events."""
    if not isinstance(bundle, dict) or "cards" not in bundle:
        bundle = load_bundle(bundle)
    events = select_events(bundle, as_of)
    notes = copy.deepcopy(bundle["notes"])
    for event in events:
        notes = apply_event_to_notes(notes, event)
    return {
        "bundle": bundle,
        "as_of": as_of if as_of is not None else "current",
        "events_applied": events,
        "cards": bundle["cards"],
        "notes": notes,
    }


def load_event(source: Union[str, Path, Dict[str, Any]]) -> Dict[str, Any]:
    if isinstance(source, dict):
        return source
    return json.loads(Path(source).read_text(encoding="utf-8"))
