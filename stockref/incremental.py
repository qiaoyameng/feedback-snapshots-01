"""Incremental re-verification after a description change.

When a description candidate is withdrawn or restored, only cards whose
reference chain can reach that identifier are re-resolved.  The reverse
dependency graph is scoped by repository, so a change in 甲 never touches 乙's
same-named ``s4`` cards, and unrelated regions of 甲 keep serving their
previous results.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Set, Tuple

from .bundle import apply_event_to_notes, build_state, load_bundle, load_event
from .resolver import assemble_report, resolve_card

CardKey = Tuple[str, str]
NoteKey = Tuple[str, str]


def build_reverse_index(state: Dict[str, Any]) -> Dict[NoteKey, List[Dict[str, str]]]:
    """Map ``(repo, referenced_identifier)`` to dependents.

    Dependents are cards (``kind='card'``) and descriptions whose own
    ``data-stock-ref`` points at the identifier (``kind='note'``).
    """
    reverse: Dict[NoteKey, List[Dict[str, str]]] = defaultdict(list)

    for card in state["cards"]:
        if card.get("ref"):
            reverse[(card["repo"], card["ref"])].append({
                "kind": "card",
                "id": card["card_id"],
                "repo": card["repo"],
                "source_id": card.get("source_id"),
            })

    for note in state["notes"]:
        if note.get("ref"):
            reverse[(note["repo"], note["ref"])].append({
                "kind": "note",
                "id": note["note_id"],
                "repo": note["repo"],
                "candidate_id": note["candidate_id"],
                "source_id": note.get("source_id"),
            })

    return reverse


def affected_closure(state: Dict[str, Any], event: Dict[str, Any]
                     ) -> Tuple[Set[CardKey], Set[NoteKey], List[Dict[str, Any]]]:
    """Return affected card keys, reached note keys and the propagation trace."""
    reverse = build_reverse_index(state)
    start_key: NoteKey = (event["repo"], event["note_id"])
    affected_cards: Set[CardKey] = set()
    reached_notes: Set[NoteKey] = {start_key}
    trace: List[Dict[str, Any]] = []
    frontier: List[NoteKey] = [start_key]

    while frontier:
        key = frontier.pop()
        for dependent in reverse.get(key, []):
            if dependent["kind"] == "card":
                card_key = (dependent["repo"], dependent["id"])
                if card_key not in affected_cards:
                    affected_cards.add(card_key)
                    trace.append({
                        "from": {"repo": key[0], "note_id": key[1]},
                        "to": {"kind": "card", "repo": dependent["repo"], "card_id": dependent["id"]},
                    })
            else:
                note_key = (dependent["repo"], dependent["id"])
                if note_key not in reached_notes:
                    reached_notes.add(note_key)
                    frontier.append(note_key)
                    trace.append({
                        "from": {"repo": key[0], "note_id": key[1]},
                        "to": {"kind": "note", "repo": dependent["repo"], "note_id": dependent["id"]},
                    })

    return affected_cards, reached_notes, trace


def _region_groups(bundle: Dict[str, Any], card_reports: List[Dict[str, Any]],
                   rechecked_keys: Set[CardKey]) -> List[Dict[str, Any]]:
    groups: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for report in card_reports:
        key = (report["repo"], report["source_id"])
        group = groups.setdefault(key, {
            "repo": report["repo"],
            "source_id": report["source_id"],
            "source_kind": report.get("source_kind"),
            "source_label": report.get("source_label"),
            "origin_label": report.get("origin_label"),
            "rechecked_card_ids": [],
            "unchanged_card_ids": [],
        })
        card_key = (report["repo"], report["card_id"])
        if card_key in rechecked_keys:
            group["rechecked_card_ids"].append(report["card_id"])
        else:
            group["unchanged_card_ids"].append(report["card_id"])

    ordered = []
    for source in sorted(bundle["sources"], key=lambda item: item.get("order", 0)):
        key = (source["repo"], source["id"])
        if key in groups:
            ordered.append(groups[key])
    for key, group in groups.items():
        if key not in {(source["repo"], source["id"]) for source in bundle["sources"]}:
            ordered.append(group)
    return ordered


def recheck_after(bundle: Any, event: Any, baseline_as_of: Any = "initial"
                  ) -> Dict[str, Any]:
    """Apply one change event and re-resolve only the cards it can affect.

    Returns the rechecked card reports, the preserved unchanged reports,
    region-scoped scope and a merged current report.
    """
    if not isinstance(bundle, dict) or "cards" not in bundle:
        bundle = load_bundle(bundle)
    event = load_event(event)

    baseline_state = build_state(bundle, baseline_as_of)
    baseline_reports = [resolve_card(card, baseline_state) for card in baseline_state["cards"]]
    baseline_by_key = {(report["repo"], report["card_id"]): report for report in baseline_reports}

    affected_keys, reached_notes, trace = affected_closure(baseline_state, event)

    after_notes = apply_event_to_notes(baseline_state["notes"], event)
    after_state = dict(baseline_state)
    after_state["notes"] = after_notes
    after_reports = [resolve_card(card, after_state) for card in after_state["cards"]]
    after_by_key = {(report["repo"], report["card_id"]): report for report in after_reports}

    ordered_card_keys = [(card["repo"], card["card_id"]) for card in baseline_state["cards"]]
    rechecked_reports = [after_by_key[key] for key in ordered_card_keys if key in affected_keys]
    unchanged_reports = [baseline_by_key[key] for key in ordered_card_keys if key not in affected_keys]

    merged_reports: List[Dict[str, Any]] = []
    recomputed_count = 0
    for key in ordered_card_keys:
        if key in affected_keys:
            merged_reports.append(after_by_key[key])
            recomputed_count += 1
        else:
            merged_reports.append(baseline_by_key[key])

    current_report = assemble_report(
        bundle,
        f"after-event:{event.get('id') or event.get('seq')}",
        merged_reports,
        baseline_state["events_applied"] + [event],
    )
    baseline_report = assemble_report(
        bundle,
        baseline_state["as_of"],
        baseline_reports,
        baseline_state["events_applied"],
    )

    regions = _region_groups(bundle, merged_reports, affected_keys)
    unchanged_regions = [
        {
            "repo": region["repo"],
            "source_id": region["source_id"],
            "origin_label": region["origin_label"],
            "source_label": region["source_label"],
            "card_ids": region["unchanged_card_ids"],
        }
        for region in regions if not region["rechecked_card_ids"]
    ]

    changed_repo = event["repo"]
    preserved_queryable = {
        "changed_repo": changed_repo,
        "other_repos": [
            repo_id for repo_id in bundle["repos"] if repo_id != changed_repo
        ],
        "unchanged_regions": unchanged_regions,
        "note": "未受该变化影响的仓与区域继续沿用既有核对结果，保持可查。",
    }

    return {
        "schema": "stock-ref-recheck/v1",
        "question_id": bundle.get("question_id"),
        "event": event,
        "baseline_as_of": baseline_state["as_of"],
        "scope": {
            "changed_repo": changed_repo,
            "changed_note_id": event.get("note_id"),
            "changed_candidate_id": event.get("candidate_id"),
            "affected_card_keys": [
                {"repo": repo, "card_id": card_id}
                for repo, card_id in sorted(affected_keys)
            ],
            "affected_card_ids": [card_id for _, card_id in sorted(affected_keys)],
            "affected_count": len(affected_keys),
            "reached_note_keys": [
                {"repo": repo, "note_id": note_id} for repo, note_id in sorted(reached_notes)
            ],
            "propagation_trace": trace,
            "recomputed_card_count": recomputed_count,
            "recomputed_only_affected": True,
        },
        "rechecked_cards": rechecked_reports,
        "unchanged_cards": unchanged_reports,
        "regions": regions,
        "preserved_queryable": preserved_queryable,
        "baseline_report": baseline_report,
        "current_report": current_report,
    }


def apply_change(bundle: Any, event: Any, baseline_as_of: Any = "initial"
                 ) -> Dict[str, Any]:
    """Alias returning the merged current report together with the recheck scope."""
    result = recheck_after(bundle, event, baseline_as_of=baseline_as_of)
    return {"report": result["current_report"], "recheck": result}
