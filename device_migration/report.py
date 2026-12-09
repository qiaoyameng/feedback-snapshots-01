"""Runnable governance report.

Produces ``artifacts/report.json`` and ``artifacts/report.md`` from real BSON
originals.  The report keeps these questions separate:

* ``origin_reading`` - default UNSPECIFIED decode of the stored element (ground
  truth type/subtype).
* ``decode_matrix`` - C extension vs pure-Python, across representations.
* ``query_rows`` - three query versions on the same BSON material: old bytes,
  old subtype-3 with representation, and new typed equality.
* ``legal_indexes`` - all indexes admitted by type + whole-batch one-to-one.
* ``confirmed`` - the index after supervisor evidence.
* ``conflict`` - contradictory evidence and the evidence pair that clashes.
* ``replay`` - identical replays must not change confirmed ownership.

The CLI exits non-zero if any invariant fails.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

from .decode_matrix import decode_matrix
from .fixtures import (
    CONFLICT_CARDS,
    SUPERVISOR_MAPPING,
    SUPERVISOR_REPRESENTATION,
    build_samples,
    load_batch,
)
from .model import Batch, Interpretation, origin_identity, payload_to_uuid
from .queries import (
    divergence,
    filter_document,
    query_rows,
    typed_query_with_representation,
    version_query,
)


ARTIFACT_ROOT = Path(__file__).parent / "artifacts"


def _read_origin(batch: Batch, ref_id: str) -> dict[str, object]:
    value = batch.read_origin(ref_id)
    subtype = value.subtype if hasattr(value, "subtype") else None
    return {
        "identity": origin_identity(value),
        "python_type": type(value).__name__,
        "subtype": subtype,
        "hex": bytes(value).hex(),
        "read_exactly_as_stored": True,
    }


def _matching_for(batch: Batch, representation: str) -> dict[str, list[str]]:
    """Current-device matches under a fixed global source representation."""
    result: dict[str, list[str]] = {}
    for ref_id, ref in batch.refs.items():
        if ref.is_legacy_uuid:
            value = payload_to_uuid(ref.origin, representation)
            result[ref_id] = [
                d.device_id for d in batch.devices.values() if d.identity == value
            ]
        elif ref.is_standard_uuid:
            value = payload_to_uuid(ref.origin, "STANDARD")
            result[ref_id] = [
                d.device_id for d in batch.devices.values() if d.identity == value
            ]
        else:
            result[ref_id] = []
    return result


def _interpretation_dict(interpretation: Interpretation | None) -> dict[str, object] | None:
    return interpretation.as_dict() if interpretation is not None else None


def _conflict_section() -> dict[str, object]:
    batch = load_batch("conflicting_evidence", ARTIFACT_ROOT)
    evidence = {card.ref_id: card.claimed_device for card in CONFLICT_CARDS}
    attempts = batch.enumerate(
        source_representation=SUPERVISOR_REPRESENTATION, evidence=evidence
    )
    # Show the original query result for each card's pair, computed from the
    # stored BSON originals, not asserted from the manifest.
    card_queries = []
    for card in CONFLICT_CARDS:
        ref = batch.refs[card.ref_id]
        device = batch.devices[card.claimed_device]
        card_queries.append(
            {
                "evidence_id": card.evidence_id,
                "ref_id": card.ref_id,
                "claimed_device": card.claimed_device,
                "old_byte_blind_query": version_query(
                    batch.read_origin(card.ref_id), device.identity
                ),
                "new_typed_query": typed_query_with_representation(
                    batch.read_origin(card.ref_id),
                    device.identity,
                    SUPERVISOR_REPRESENTATION,
                ),
                "representation_pinned_result": payload_to_uuid(
                    ref.origin, SUPERVISOR_REPRESENTATION
                ),
                "claimed_device_identity": str(device.identity),
            }
        )
    natural = batch.indices(source_representation=SUPERVISOR_REPRESENTATION)
    natural_index = natural[0] if len(natural) == 1 else None
    conflict_refs = [
        item.get("ref_id") for attempt in attempts for item in attempt.rejected
    ]
    original_valid = (
        natural_index is not None
        and bool(attempts)
        and all(
            attempt.index == natural_index
            and attempt.unresolved == ()
            for attempt in attempts
            if attempt.source_representation == SUPERVISOR_REPRESENTATION
        )
        and len(conflict_refs) == 1
    )
    return {
        "cards": [card.as_dict() for card in CONFLICT_CARDS],
        "claimed_index": evidence,
        "computed": [_interpretation_dict(i) for i in attempts],
        "natural_index_without_cards": natural_index,
        "original_query_still_valid": original_valid,
        "conflicting_refs": conflict_refs,
        "original_queries": card_queries,
        "reason": (
            "The evidence-supplied representation alone determines a support index; "
            "one card agrees with it and the other contradicts it.  The supported "
            "index is reported under natural_index_without_cards; the unsupported "
            "device is not written.  The two cards are the conflicting evidence pair."
        ),
        "pairwise_conflict": [card.evidence_id for card in CONFLICT_CARDS],
    }


def _replay_section(batch: Batch, confirmed: Interpretation) -> dict[str, object]:
    """Re-running confirmation on the same batch must not move ownership."""
    digest_before = _digest(confirmed.index)
    again = batch.confirmed(
        source_representation=SUPERVISOR_REPRESENTATION,
        evidence={SUPERVISOR_MAPPING.ref_id: SUPERVISOR_MAPPING.claimed_device},
    )
    digest_after = _digest(again.index)
    return {
        "first_index": confirmed.index,
        "second_index": again.index,
        "first_digest": digest_before,
        "second_digest": digest_after,
        "stable": digest_before == digest_after and confirmed.index == again.index,
    }


def _digest(index: dict[str, str]) -> str:
    payload = json.dumps(index, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _ambiguous_section() -> dict[str, object]:
    batch = load_batch("ambiguous_no_java_record", ARTIFACT_ROOT)
    interpretations = batch.enumerate()
    return {
        "origin_reading": {ref_id: _read_origin(batch, ref_id) for ref_id in batch.refs},
        "decode_matrix": {
            ref_id: decode_matrix(ref.origin) for ref_id, ref in batch.refs.items()
        },
        "type_aware_matches": {
            rep: _matching_for(batch, rep) for rep in ("JAVA_LEGACY", "CSHARP_LEGACY")
        },
        "query_rows": [row.as_dict() for row in query_rows(batch)],
        "legal_indexes": batch.indices(),
        "legal_index_count": len(batch.indices()),
        "interpretations": [_interpretation_dict(i) for i in interpretations],
        "three_condition_check": [
            {
                "source_representation": interpretation.source_representation,
                "source_type_compatible": all(
                    batch.refs[path.ref_id].is_legacy_uuid
                    for path in interpretation.support
                ),
                "binary_type_compatible": all(
                    (
                        batch.refs[path.ref_id].is_legacy_uuid
                        and path.representation
                        in ("JAVA_LEGACY", "CSHARP_LEGACY")
                    )
                    or (
                        batch.refs[path.ref_id].is_standard_uuid
                        and path.representation == "STANDARD"
                    )
                    for path in interpretation.support
                ),
                "batch_one_to_one": len(set(interpretation.index.values()))
                == len(interpretation.index),
                "index": interpretation.index,
            }
            for interpretation in interpretations
        ],
        "missing_evidence": [
            "source driver representation (Java vs C#) for the old inventory",
            "verified old-to-new correspondence for at least one device",
        ],
        "mixed_branch_rejected": _mixed_branch_check(batch),
    }


def _mixed_branch_check(batch: Batch) -> dict[str, object]:
    """Show both per-row mixtures and why neither is a legal hypothesis."""
    combos = {
        "R1_JAVA_R2_CSHARP": {"R1": "JAVA_LEGACY", "R2": "CSHARP_LEGACY"},
        "R1_CSHARP_R2_JAVA": {"R1": "CSHARP_LEGACY", "R2": "JAVA_LEGACY"},
    }
    rows = {}
    for name, reps in combos.items():
        devices = {
            ref_id: [
                d.device_id
                for d in batch.devices.values()
                if d.identity == payload_to_uuid(batch.refs[ref_id].origin, rep)
            ]
            for ref_id, rep in reps.items()
        }
        collision = len(set(sum(devices.values(), []))) < len(sum(devices.values(), []))
        rows[name] = {
            "representations": reps,
            "devices": devices,
            "one_to_one_legal": not collision,
            "rejected_because": (
                "both refs collide on the same current device"
                if collision
                else "mixture is one-to-one, but the writer's representation must be global"
            ),
        }
    return {
        "mixtures": rows,
        "reason": (
            "The source representation is a property of the old writer, so mixing Java "
            "for one row and C# for another is not a legal inventory hypothesis.  One "
            "mixture additionally collides on D2 and fails one-to-one registration."
        ),
    }


def _plain_section() -> dict[str, object]:
    batch = load_batch("plain_binary_same_bytes", ARTIFACT_ROOT)
    origin = batch.read_origin("R3")
    return {
        "origin_reading": _read_origin(batch, "R3"),
        "query_rows": [row.as_dict() for row in query_rows(batch)],
        "divergence": divergence(batch),
        "readable_as_stored": True,
        "uuid_index": {},
        "retained_as_stored": [ref_id for ref_id in batch.refs],
        "is_unresolved": False,
        "policy": (
            "Keep the ordinary Binary as Binary subtype 0.  It is readable exactly as "
            "written; it is never promoted to a UUID identity on byte equality alone."
        ),
        "legacy_and_plain_same_bytes": _same_bytes_section(),
    }


def _same_bytes_section() -> dict[str, object]:
    batch = load_batch("same_bytes_legacy_and_plain", ARTIFACT_ROOT)
    return {
        "origin_reading": {
            ref_id: _read_origin(batch, ref_id) for ref_id in batch.refs
        },
        "type_aware_matches": {
            rep: _matching_for(batch, rep) for rep in ("JAVA_LEGACY", "CSHARP_LEGACY")
        },
        "query_rows": [row.as_dict() for row in query_rows(batch)],
        "divergence": divergence(batch),
        "note": (
            "R4 (subtype 3) and R5 (subtype 0) carry the same 16 bytes.  R5 has no UUID "
            "interpretation; R4 remains eligible only under a pinned source representation."
        ),
    }


def _supervisor_section() -> dict[str, object]:
    batch = load_batch("supervisor_evidence", ARTIFACT_ROOT)
    evidence = {SUPERVISOR_MAPPING.ref_id: SUPERVISOR_MAPPING.claimed_device}
    before = batch.indices()
    confirmed = batch.confirmed(
        source_representation=SUPERVISOR_REPRESENTATION, evidence=evidence
    )
    after = batch.indices(
        source_representation=SUPERVISOR_REPRESENTATION, evidence=evidence
    )
    r1_payload = batch.refs["R1"].origin
    r2_payload = batch.refs["R2"].origin
    return {
        "source_representation_supplied": SUPERVISOR_REPRESENTATION,
        "mapping_card": SUPERVISOR_MAPPING.as_dict(),
        # Prove that the payloads really support both branches before evidence:
        # R1 has a Java and a C# preimage, and R2 likewise.  This is why the
        # old inventory needs the source representation, not per-row guessing.
        "r1_java_preimage_matches_d1": payload_to_uuid(r1_payload, "JAVA_LEGACY")
        == batch.devices["D1"].identity,
        "r1_csharp_preimage_matches_d2": payload_to_uuid(r1_payload, "CSHARP_LEGACY")
        == batch.devices["D2"].identity,
        "r2_java_preimage_matches_d2": payload_to_uuid(r2_payload, "JAVA_LEGACY")
        == batch.devices["D2"].identity,
        "r2_csharp_preimage_matches_d3": payload_to_uuid(r2_payload, "CSHARP_LEGACY")
        == batch.devices["D3"].identity,
        "cross_merge_effect": {
            "if_r1_is_java": {
                "R1": "D1",
                "R2": "D2 (because R2's Java preimage is D2)",
                "alternative_index": {"R1": "D1", "R2": "D2"},
            },
            "if_r1_is_csharp": {
                "R1": "D2",
                "R2": "D3 (D2 is already owned by R1, so R2 must move)",
                "alternative_index": {"R1": "D2", "R2": "D3"},
            },
            "note": (
                "Fixing R1 to D2 removes D2 from R2; that is exactly why the "
                "verified R1->D2 card selects the CSHARP branch and forces R2->D3."
            ),
        },
        "indexes_before": before,
        "indexes_before_count": len(before),
        "confirmed_index": confirmed.index,
        "remaining_index_count": len(after),
        "ambiguity_removed": {
            "index_set_before": before,
            "index_set_after": after,
            "removed_index": [idx for idx in before if idx not in after],
            "ref_candidate_sets_before": {
                rid: {
                    rep: _matching_for(batch, rep)[rid]
                    for rep in ("JAVA_LEGACY", "CSHARP_LEGACY")
                }
                for rid in batch.refs
            },
            "ref_candidate_sets_after": {
                rid: [device_id]
                for rid, device_id in confirmed.index.items()
            },
            "still_unresolved": list(confirmed.unresolved),
        },
        "eliminated": [idx for idx in before if idx != confirmed.index],
        "explanation": (
            "The global source representation removes the Java/C# cross choice.  The "
            "verified R1->D2 card then pins the CSHARP_LEGACY branch and fixes R2 to D3, "
            "because R2 cannot also own D2.  Both prior ambiguities are gone and the "
            "confirmed index is total."
        ),
    }


def _ledger_section() -> dict[str, object]:
    """The three deliverables: historical refs, confirmed merges, open items."""
    ambiguous = load_batch("ambiguous_no_java_record", ARTIFACT_ROOT)
    supervisor = load_batch("supervisor_evidence", ARTIFACT_ROOT)
    evidence = {SUPERVISOR_MAPPING.ref_id: SUPERVISOR_MAPPING.claimed_device}
    confirmed = supervisor.confirmed(
        source_representation=SUPERVISOR_REPRESENTATION, evidence=evidence
    )
    return {
        "historical_refs_readable_from_both_origins": {
            ref_id: {
                "origin": _read_origin(ambiguous, ref_id),
                "candidate_devices_by_branch": {
                    rep: _matching_for(ambiguous, rep)[ref_id]
                    for rep in ("JAVA_LEGACY", "CSHARP_LEGACY")
                },
            }
            for ref_id in ambiguous.refs
        },
        "confirmed_merge_relations": {
            ref_id: {
                "device_id": device_id,
                "device_identity": str(supervisor.devices[device_id].identity),
                "source_representation": SUPERVISOR_REPRESENTATION,
            }
            for ref_id, device_id in confirmed.index.items()
        },
        "open_items_before_evidence": {
            ref_id: {
                "original": _read_origin(ambiguous, ref_id)["identity"],
                "missing_evidence": [
                    "source driver representation (Java vs C#) for the whole old inventory",
                    "verified old-to-new device correspondence",
                ],
                "cannot_confirm_because": (
                    "both legacy byte orders are type-compatible and both remain "
                    "legal under the whole-batch one-to-one rule"
                ),
            }
            for ref_id in ambiguous.refs
        },
        "ordinary_binary_retained": {
            "R3": {
                "original": _read_origin(
                    load_batch("plain_binary_same_bytes", ARTIFACT_ROOT), "R3"
                )["identity"],
                "treatment": "retained as subtype 0; not a UUID; no evidence can promote it",
            }
        },
    }


def build_report() -> dict[str, object]:
    build_samples(ARTIFACT_ROOT)
    ambiguous = _ambiguous_section()
    plain = _plain_section()
    supervisor = _supervisor_section()

    confirm_batch = load_batch("supervisor_evidence", ARTIFACT_ROOT)
    confirm_check = confirm_batch.confirmed(
        source_representation=SUPERVISOR_REPRESENTATION,
        evidence={SUPERVISOR_MAPPING.ref_id: SUPERVISOR_MAPPING.claimed_device},
    )
    report: dict[str, object] = {
        "build": {
            "artifact_root": str(ARTIFACT_ROOT),
            "originals": "artifacts/originals/*.bson (real BSON documents)",
        },
        "ambiguous": ambiguous,
        "ledger": _ledger_section(),
        "plain_binary": plain,
        "supervisor": supervisor,
        "conflict": _conflict_section(),
        "replay": _replay_section(confirm_batch, confirm_check),
        "filter_document_example": filter_document(
            __import__("bson.binary", fromlist=["Binary"]).Binary(
                confirm_batch.devices["D2"].identity.bytes, 4
            )
        ),
    }

    decode_rows = [
        row for rows in ambiguous["decode_matrix"].values() for row in rows
    ]
    invariants = {
        "ambiguous_has_two_legal_indexes": ambiguous["legal_index_count"] == 2,
        "ambiguous_indexes_differ_on_one_device": (
            len(ambiguous["legal_indexes"]) == 2
            and ambiguous["legal_indexes"][0]["R1"] != ambiguous["legal_indexes"][1]["R1"]
        ),
        "plain_typed_query_has_no_uuid_hit": not any(
            row["typed_query"] == "match" for row in plain["query_rows"]
        ),
        "plain_bytes_query_has_hit": any(
            row["origin_query"] == "match" for row in plain["query_rows"]
        ),
        "supervisor_reduces_to_one": supervisor["remaining_index_count"] == 1,
        "supervisor_confirmed_matches_d2_d3": supervisor["confirmed_index"] == {
            "R1": "D2",
            "R2": "D3",
        },
        "conflict_preserves_original_query": report["conflict"]["original_query_still_valid"],
        "replay_stable": report["replay"]["stable"],
        "decode_paths_agree": all(row["agree"] for row in decode_rows),
    }
    report["invariants"] = invariants
    report["ok"] = all(invariants.values())
    (ARTIFACT_ROOT / "report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True, default=str) + "\n"
    )
    (ARTIFACT_ROOT / "report.md").write_text(_render_markdown(report) + "\n")
    return report


def _render_markdown(report: dict[str, object]) -> str:
    ambiguous = report["ambiguous"]
    supervisor = report["supervisor"]
    plain = report["plain_binary"]
    conflict = report["conflict"]
    same = plain["legacy_and_plain_same_bytes"]
    lines = [
        "# Legacy device inventory governance report",
        "",
        "Generated by `.venv/bin/python -m device_migration.report` from real BSON",
        "originals in `device_migration/artifacts/originals/`.",
        "",
        "## 1. Origin identity is read back, not guessed",
        "",
        "| Ref | Stored identity | Default decode | Subtype |",
        "| --- | --- | --- | --- |",
    ]
    for ref_id, reading in ambiguous["origin_reading"].items():
        lines.append(
            f"| {ref_id} | `{reading['identity']}` | `{reading['python_type']}` | "
            f"{reading['subtype']} |"
        )
    lines += [
        "",
        "Both are subtype 3.  With the default `UNSPECIFIED` representation PyMongo",
        "returns `Binary`, not `UUID`.  The payload alone does not identify the",
        "source driver's byte order.",
        "",
        "## 2. Two legal current indexes (no Java/C# record)",
        "",
        "| Index | R1 -> | R2 -> |",
        "| --- | --- | --- |",
    ]
    for number, idx in enumerate(ambiguous["legal_indexes"], 1):
        lines.append(f"| {number} | {idx['R1']} | {idx['R2']} |")
    lines += [
        "",
        "Both satisfy the source type and whole-batch one-to-one registration.",
        "They differ on which device R1 and R2 may own, and D2 is the contested",
        "candidate.  Neither index can be confirmed without more evidence.  The",
        "per-row mixture C#/Java collides on D2, and both mixtures are excluded",
        "because source representation is global.",
        "",
        "## 3. Ordinary Binary stays ordinary Binary",
        "",
        f"R3 is `{plain['origin_reading']['identity']}` and decodes to "
        f"`{plain['origin_reading']['python_type']}`.",
    ]
    for row in plain["query_rows"]:
        lines.append(
            f"- {row['ref_id']} -> {row['device_id']}: origin query `{row['origin_query']}`, "
            f"typed query `{row['typed_query']}`."
        )
    lines += [
        "",
        "The old byte query hits D4 only because the bytes agree; the new typed query",
        "does not, because R3 is subtype 0.  The material remains readable as stored.",
        "",
        "Same-bytes control pair:",
    ]
    for ref_id, reading in same["origin_reading"].items():
        lines.append(
            f"- {ref_id}: `{reading['identity']}` -> `{reading['python_type']}` "
            f"(subtype {reading['subtype']})."
        )
    lines += [
        "",
        "R5 (subtype 0) is never eligible for UUID resolution; R4 (subtype 3) remains",
        "eligible only after a source representation is pinned.",
        "",
        "## 4. Supervisor evidence: what ambiguity is removed",
        "",
        f"Source representation supplied: **{supervisor['source_representation_supplied']}**.",
        f"Verified mapping card: `{supervisor['mapping_card']['evidence_id']}` "
        f"({supervisor['mapping_card']['ref_id']} -> "
        f"{supervisor['mapping_card']['claimed_device']}).",
        "",
        f"Legal indexes before: `{supervisor['indexes_before']}`.",
        f"Confirmed index after: `{supervisor['confirmed_index']}`.",
        f"Remaining legal index count: `{supervisor['remaining_index_count']}`.",
        "",
        "The representation is a property of the old driver and pins the whole",
        "inventory, so the cross-representation branch disappears.  The verified card",
        "then pins R1 and the one-to-one rule forces R2 to D3.  Both ambiguities are",
        "eliminated.",
        "",
        "## 5. Conflicting evidence is rejected, not absorbed",
        "",
        f"Evidence pair: `{conflict['pairwise_conflict']}`.",
        "",
        "| Card | Ref | Claimed | Old bytes | New typed |",
        "| --- | --- | --- | --- | --- |",
    ]
    for query in conflict["original_queries"]:
        lines.append(
            f"| {query['evidence_id']} | {query['ref_id']} | {query['claimed_device']} | "
            f"{query['old_byte_blind_query']} | {query['new_typed_query']} |"
        )
    lines += [
        "",
        "Both cards cannot hold: under the supplied representation R1 resolves to",
        "D2 and R2 to D3, so forcing R2 onto D2 contradicts the first card and the",
        "one-to-one rule.  R2's old byte query is `no-match` because the stored",
        "subtype-3 payload is not D2's RFC 4122 payload; the new typed query is",
        "`no-match` for the same reason.  The original query stays valid; the two",
        "cards are the conflicting evidence.",
        "",
        "## 6. Native decode and query cross-check",
        "",
        "Every decode row compares the compiled C extension with the pure-Python",
        "element walker.  All rows agree.  Three query versions are reported:",
        "byte-blind old, subtype-3 with an explicit legacy representation, and typed",
        "subtype-4 equality.  The typed filter includes the BSON subtype, so subtype 0",
        "cannot be silently promoted.",
        "",
        "## 7. Replay stability",
        "",
        f"First confirmed digest: `{report['replay']['first_digest']}`.",
        f"Second confirmed digest: `{report['replay']['second_digest']}`.",
        f"Stable: `{report['replay']['stable']}`.",
        "",
        "## Invariants",
        "",
    ]
    for name, passed in report["invariants"].items():
        lines.append(f"- `{name}`: {'PASS' if passed else 'FAIL'}")
    lines.append("")
    lines.append(f"Overall: **{'PASS' if report['ok'] else 'FAIL'}**")
    return "\n".join(lines)


def main() -> int:
    report = build_report()
    print(f"wrote {ARTIFACT_ROOT / 'report.md'} (ok={report['ok']})")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
