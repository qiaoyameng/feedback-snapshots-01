"""Reference-chain resolution and the stock verification report.

Resolution is scoped by repository: identifiers such as ``s4`` in 甲 and 乙
are independent even when spelled identically.  A card without
``data-stock-ref`` is served from its own card face.  A referenced card walks
description-to-description edges.  Only a card whose chain reaches exactly one
currently-visible official terminal description is ``confirmed`` and carries
stock.  Cycles and competing official candidates produce a ``pending_review``
result with the reason code and the chain visible at resolution time.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .bundle import REPORT_SCHEMA, build_state, load_bundle

REASON_CYCLE = "cycle"
REASON_DUPLICATE_OFFICIAL = "duplicate_official"
REASON_REFERENCE_WITHDRAWN = "reference_withdrawn"
REASON_REFERENCE_NOT_FOUND = "reference_not_found"

PENDING_MESSAGES = {
    REASON_CYCLE: "引用链形成循环，无法到达唯一的终端正式说明，需人工待核",
    REASON_DUPLICATE_OFFICIAL: "同一标识当前可见两份及以上正式说明，存在并列正式候选，需人工待核",
    REASON_REFERENCE_WITHDRAWN: "引用的说明已撤回，且当前没有唯一有效的正式替代，需人工待核",
    REASON_REFERENCE_NOT_FOUND: "引用的标识在本仓当前可见来源中没有任何说明，需人工待核",
}

STATUS_CONFIRMED = "confirmed"
STATUS_PENDING = "pending_review"


def source_brief(record: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "source_kind": record.get("source_kind"),
        "source_id": record.get("source_id"),
        "source_label": record.get("source_label"),
        "origin_label": record.get("origin_label"),
    }


def candidate_brief(note: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "candidate_id": note["candidate_id"],
        "note_id": note["note_id"],
        "repo": note["repo"],
        "status": note["status"],
        "formal": bool(note.get("formal", note["status"] == "official")),
        "stock": note.get("stock"),
        "ref": note.get("ref"),
        "text": note.get("text", ""),
        **source_brief(note),
        "location": note.get("location", {}),
    }


def official_candidates(state: Dict[str, Any], repo: str, note_id: str) -> List[Dict[str, Any]]:
    return [
        note for note in state["notes"]
        if note["repo"] == repo and note["note_id"] == note_id and note.get("status") == "official"
    ]


def all_records_for(state: Dict[str, Any], repo: str, note_id: str) -> List[Dict[str, Any]]:
    return [
        note for note in state["notes"]
        if note["repo"] == repo and note["note_id"] == note_id
    ]


def _card_chain_hop(card: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "step": 1,
        "kind": "card",
        "id": card["card_id"],
        "repo": card["repo"],
        "role": "card",
        "ref": card.get("ref"),
        **source_brief(card),
    }


def _note_hop(step: int, note_id: str, ref: Optional[str],
              selected: Optional[Dict[str, Any]],
              visible_candidates: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    hop: Dict[str, Any] = {
        "step": step,
        "kind": "note_ref",
        "id": note_id,
        "role": "description",
        "note_id": note_id,
        "ref": ref,
    }
    if selected is not None:
        hop["selected_candidate"] = candidate_brief(selected)
        hop["source"] = source_brief(selected)
    if visible_candidates is not None:
        hop["visible_candidates"] = [candidate_brief(item) for item in visible_candidates]
    return hop


def _pending(reason: str, chain: List[Dict[str, Any]], extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    payload = {
        "code": reason,
        "reason": PENDING_MESSAGES[reason],
        "visible_chain": chain,
    }
    if extra:
        payload.update(extra)
    return payload


def resolve_card(card: Dict[str, Any], state: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve one card against a visible state and return the output card record."""
    repo = card["repo"]
    base = {
        "card_id": card["card_id"],
        "repo": repo,
        "repo_label": state["bundle"]["repos"].get(repo, {}).get("label", repo),
        "name": card.get("name") or card["card_id"],
        "card_text": card.get("card_text", ""),
        "data_stock_ref": card.get("ref"),
        "release_prepared": bool(card.get("release_prepared", False)),
        "source": {
            "kind": card.get("source_kind"),
            "id": card.get("source_id"),
            "label": card.get("source_label"),
            "origin_label": card.get("origin_label"),
        },
        **source_brief(card),
        "location": card.get("location", {}),
        "chain": [],
        "pending": None,
        "stock": None,
        "stock_source": None,
        "resolved_text": None,
        "status": STATUS_PENDING,
        "resolution": None,
        "confirmed": False,
    }

    card_hop = _card_chain_hop(card)
    chain: List[Dict[str, Any]] = [card_hop]

    if not card.get("ref"):
        face_stock = card.get("face_stock")
        base.update({
            "status": STATUS_CONFIRMED,
            "resolution": "card_face",
            "confirmed": True,
            "stock": face_stock,
            "stock_source": {
                "type": "card_face",
                "card_id": card["card_id"],
                "source_id": card.get("source_id"),
            } if face_stock is not None else None,
            "resolved_text": card.get("card_text", ""),
            "chain": chain,
        })
        card_hop["resolved"] = True
        return base

    visited_note_ids: List[str] = []
    current_ref = card["ref"]
    step = 2

    while True:
        if current_ref in visited_note_ids:
            cycle_path = visited_note_ids + [current_ref]
            chain.append(_note_hop(step, current_ref, current_ref, None))
            base["chain"] = chain
            base["pending"] = _pending(
                REASON_CYCLE,
                chain,
                {"cycle_path": cycle_path, "cycle": " -> ".join(
                    [card["card_id"]] + cycle_path)},
            )
            return base

        visited_note_ids.append(current_ref)
        candidates = official_candidates(state, repo, current_ref)
        records = all_records_for(state, repo, current_ref)

        if not candidates:
            chain.append(_note_hop(step, current_ref, None, None, records))
            if records and any(item.get("status") == "withdrawn" for item in records):
                reason = REASON_REFERENCE_WITHDRAWN
            else:
                reason = REASON_REFERENCE_NOT_FOUND
            base["chain"] = chain
            base["pending"] = _pending(
                reason, chain,
                {"identifier": current_ref, "available_records": [candidate_brief(item) for item in records]},
            )
            return base

        if len(candidates) >= 2:
            hop = _note_hop(step, current_ref, None, None, candidates)
            chain.append(hop)
            base["chain"] = chain
            base["pending"] = _pending(
                REASON_DUPLICATE_OFFICIAL,
                chain,
                {
                    "identifier": current_ref,
                    "candidates": [candidate_brief(item) for item in candidates],
                    "candidate_count": len(candidates),
                },
            )
            return base

        selected = candidates[0]
        chain.append(_note_hop(step, current_ref, selected.get("ref"), selected))
        step += 1

        if selected.get("ref"):
            current_ref = selected["ref"]
            continue

        base.update({
            "status": STATUS_CONFIRMED,
            "resolution": "reference_chain",
            "confirmed": True,
            "stock": selected.get("stock"),
            "stock_source": {
                "type": "note",
                "repo": repo,
                "note_id": selected["note_id"],
                "candidate_id": selected["candidate_id"],
                "source_id": selected.get("source_id"),
                "source_kind": selected.get("source_kind"),
            },
            "resolved_text": selected.get("text", ""),
            "chain": chain,
        })
        card_hop["resolved"] = True
        return base


def summarize(card_reports: List[Dict[str, Any]]) -> Dict[str, Any]:
    by_status = {STATUS_CONFIRMED: 0, STATUS_PENDING: 0}
    reasons: Dict[str, int] = {}
    with_stock = 0
    face_only = 0
    referenced = 0
    for report in card_reports:
        by_status[report["status"]] = by_status.get(report["status"], 0) + 1
        if report["status"] == STATUS_CONFIRMED:
            if report.get("stock") is not None:
                with_stock += 1
            if report.get("resolution") == "card_face":
                face_only += 1
            else:
                referenced += 1
        elif report.get("pending"):
            code = report["pending"]["code"]
            reasons[code] = reasons.get(code, 0) + 1
    return {
        "total_cards": len(card_reports),
        "confirmed": by_status.get(STATUS_CONFIRMED, 0),
        "pending_review": by_status.get(STATUS_PENDING, 0),
        "with_stock": with_stock,
        "face_only_cards": face_only,
        "reference_resolved_cards": referenced,
        "pending_reasons": reasons,
    }


def assemble_report(bundle: Dict[str, Any], as_of_label: str,
                    card_reports: List[Dict[str, Any]],
                    applied_events: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    repos_groups: List[Dict[str, Any]] = []
    for repo_id, repo_info in bundle["repos"].items():
        group_cards = [report for report in card_reports if report["repo"] == repo_id]
        repos_groups.append({
            "repo": repo_id,
            "label": repo_info.get("label", repo_id),
            "name": repo_info.get("name", repo_info.get("label", repo_id)),
            "card_count": len(group_cards),
            "confirmed": sum(1 for item in group_cards if item["status"] == STATUS_CONFIRMED),
            "pending_review": sum(1 for item in group_cards if item["status"] == STATUS_PENDING),
            "cards": group_cards,
        })
    for report in card_reports:
        if not any(group["repo"] == report["repo"] for group in repos_groups):
            repos_groups.append({
                "repo": report["repo"],
                "label": report.get("repo_label", report["repo"]),
                "name": report.get("repo_label", report["repo"]),
                "card_count": 1,
                "confirmed": int(report["status"] == STATUS_CONFIRMED),
                "pending_review": int(report["status"] == STATUS_PENDING),
                "cards": [report],
            })

    return {
        "schema": REPORT_SCHEMA,
        "question_id": bundle.get("question_id"),
        "name": bundle.get("name", ""),
        "as_of": as_of_label,
        "applied_event_ids": [event.get("id") or event.get("seq") for event in (applied_events or [])],
        "repos": repos_groups,
        "cards": card_reports,
        "pending_cards": [report for report in card_reports if report["status"] == STATUS_PENDING],
        "summary": summarize(card_reports),
    }


def build_report(bundle: Any, as_of: Optional[Any] = None) -> Dict[str, Any]:
    """Build the full 出件 report for a bundle (path/dict/Bundle dict) at ``as_of``."""
    if not isinstance(bundle, dict) or "cards" not in bundle:
        bundle = load_bundle(bundle)
    state = build_state(bundle, as_of)
    card_reports = [resolve_card(card, state) for card in state["cards"]]
    as_of_label = state["as_of"]
    return assemble_report(bundle, as_of_label, card_reports, state["events_applied"])


def resolve_bundle(bundle: Any, as_of: Optional[Any] = None) -> Dict[str, Any]:
    """Alias for :func:`build_report`."""
    return build_report(bundle, as_of=as_of)
