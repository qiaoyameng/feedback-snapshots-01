"""Determination engine for retiring the legacy CloudEvents schema.

Inputs: sealed archive catalog, append-only receipt ledger, and a durable
per-volume inspection checkpoint.  Output: per-consumer retirement scope plus
the old segments that block it and the segments with insufficient evidence.

Design invariants
-----------------
* Receipts are applied in recorded order; a later cancellation subtracts from
  an earlier approval.
* Only receipts with provenance evidence can move coverage.
* A consumer is never declared retirable over a segment that was never
  approved, was later cancelled, or sits on an old volume that could not be
  cold-read with both SDK generations.
* An unlisted volume containing archive events is a hidden replay dependency.
  The *consumer of the referring archive event* loses that volume's epoch from
  its retirable scope, even though the hidden file itself has no catalog entry.
* An incremental run reuses checkpointed volumes by file identity (stat only),
  so appending one receipt costs no archive bytes on unchanged volumes.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from . import coverage, inspect as inspect_mod, meter
from .archive import Catalog, load_provenance, load_receipts

WINDOW: coverage.Interval = (date(2025, 1, 1), date(2025, 6, 30))


def _intersect(
    intervals: list[coverage.Interval], other: coverage.Interval
) -> list[coverage.Interval]:
    return coverage.normalise(
        (max(a, other[0]), min(b, other[1]))
        for a, b in intervals
        if not (b < other[0] or a > other[1])
    )


def run_checks(
    root: Path,
    catalog: Catalog,
    store: inspect_mod.InspectionStore,
    *,
    verify_cold: bool,
    refresh: bool,
) -> tuple[list[dict[str, Any]], int]:
    """Inspect every catalog volume, reusing checkpoint entries where valid.

    Returns the volume rows and how many rows were reused without archive
    bytes.  ``refresh`` disables reuse entirely.
    """

    rows: list[dict[str, Any]] = []
    reused = 0
    for meta in catalog.iter_volumes():
        path = catalog.volume_path(root, meta)
        entry = None if refresh else store.get(meta.name)
        if entry is not None and inspect_mod.reusable(
            entry, meta, path, verify_cold=verify_cold
        ):
            rows.append(entry.to_dict())
            reused += 1
            continue

        row = inspect_mod.inspect_volume(
            root, catalog, meta, verify_cold=verify_cold
        )
        store.put(row)
        rows.append(row.to_dict())
    return rows, reused


def _hidden_findings(
    root: Path,
    catalog: Catalog,
    volume_rows: list[dict[str, Any]],
    *,
    verify_cold: bool,
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, str]]]]:
    """Return hidden findings and per-consumer blocked rows caused by them."""

    findings = inspect_mod.discover_hidden_volumes(root, catalog)
    if not verify_cold:
        return findings, {}
    # Dependency attribution is only sound when every catalog volume that
    # still claims to be readable was deliberately cold-read; a blocked volume
    # is already excluded from the retirable scope, so it cannot hide a usable
    # dependency silently.
    unverified = [
        row
        for row in volume_rows
        if row["lane"] == "cold" and row["status"] == "verified" and not row["cold_read"]
    ]
    if unverified:
        raise RuntimeError(
            f"dependency scan requires cold-read volumes; {len(unverified)} unverified"
        )
    blocked: dict[str, list[dict[str, str]]] = {}
    known = {row["name"]: row for row in volume_rows}
    cataloged = set(catalog.volumes)

    # A dependency named by a verified old volume and absent from the catalog
    # is a hidden dependency whether or not its bytes are present locally.
    # Missing bytes make the dependency worse, not inert.
    references: dict[str, list[dict[str, Any]]] = {}
    for row in volume_rows:
        for dependency in row.get("dependencies", []):
            if dependency in cataloged:
                continue
            references.setdefault(dependency, []).append(row)
    for finding in findings:
        if finding["status"] != "discovered" or not finding["referenced"]:
            continue
        references.setdefault(finding["name"], []).append(known.get(finding["name"], {}))

    for dependency, rows in references.items():
        for row in rows:
            if not row:
                continue
            blocked.setdefault(row["consumer"], []).append(
                {
                    "volume": row["name"],
                    "epoch": row["epoch"],
                    "reason": f"hidden replay dependency {dependency!r} is not cataloged",
                    "kind": "hidden-dependency",
                }
            )
    return findings, blocked


def determine(
    root: Path | str,
    *,
    as_of: str = "2025-12-09",
    checkpoint: Path | str | None = None,
    verify_cold: bool = True,
    refresh: bool = False,
) -> dict[str, Any]:
    """Run one determination and return a JSON-serialisable report."""

    root = Path(root)
    decision_date = date.fromisoformat(as_of)
    catalog = Catalog.load(root)
    checkpoint_path = (
        Path(checkpoint) if checkpoint is not None else root / ".inspection.jsonl"
    )

    with meter.scope() as billed:
        compat, core = load_receipts(root)
        if compat != core:
            raise RuntimeError("receipt log read differently by the two SDK generations")
        provenance = load_provenance(root)
        states = coverage.build_coverage(core, provenance, as_of=decision_date)
        store = inspect_mod.InspectionStore.load(checkpoint_path)
        volume_rows, reused = run_checks(
            root,
            catalog,
            store,
            verify_cold=verify_cold,
            refresh=refresh,
        )
        findings, hidden_blocked = _hidden_findings(
            root, catalog, volume_rows, verify_cold=verify_cold
        )

    by_consumer: dict[str, list[dict[str, Any]]] = {}
    for row in volume_rows:
        by_consumer.setdefault(row["consumer"], []).append(row)

    consumers: list[dict[str, Any]] = []
    for consumer, meta in sorted(catalog.consumers.items()):
        state = states.setdefault(consumer, coverage.CoverageState(consumer))
        approved = state.approved
        covered = state.intervals
        never = coverage.uncovered(approved, WINDOW)

        # Report the *effective* revocation: an approved range that is no
        # longer covered at the decision date.  A still-later re-approval
        # restores the range, so the historical cancellation does not linger
        # here as a phantom block.
        still_uncovered = coverage.uncovered(covered, WINDOW)
        revoked = coverage.normalise(
            part for span in still_uncovered for part in _intersect(approved, span)
        )

        retirable = list(covered)
        blocked: list[dict[str, Any]] = []
        for row in by_consumer.get(consumer, []):
            if row["lane"] != "cold":
                continue
            day = date.fromisoformat(row["epoch"])
            if row["status"] != "verified":
                retirable = coverage.subtract(retirable, (day, day))
                blocked.append(
                    {
                        "volume": row["name"],
                        "epoch": row["epoch"],
                        "reason": row["reason"],
                        "kind": "unverifiable-old-volume",
                    }
                )
        for row in hidden_blocked.get(consumer, []):
            day = date.fromisoformat(row["epoch"])
            retirable = coverage.subtract(retirable, (day, day))
            blocked.append(row)

        issues = [
            {"receipt_id": issue.receipt_id, "reason": issue.reason}
            for issue in state.issues
        ]
        cold_rows = [row for row in by_consumer.get(consumer, []) if row["lane"] == "cold"]
        verdict = _verdict(
            retirable=retirable,
            revoked=revoked,
            never=never,
            issues=issues,
            cold_rows=cold_rows,
        )
        consumers.append(
            {
                "consumer": consumer,
                "cohort": meta.notes,
                "verdict": verdict,
                "approved_ranges": coverage.span_list(approved),
                "covered_ranges": coverage.span_list(covered),
                "retirable_scope": coverage.span_list(retirable),
                "never_approved": coverage.span_list(never),
                "revoked_segments": coverage.span_list(revoked),
                "revocation_history": coverage.span_list(
                    coverage.normalise(
                        part
                        for span in state.cancelled
                        for part in _intersect(approved, span)
                    )
                ),
                "blocked_segments": blocked,
                "evidence_issues": issues,
                "volumes": {
                    "cold_total": len(cold_rows),
                    "cold_verified": sum(
                        1 for row in cold_rows if row["status"] == "verified"
                    ),
                    "cold_blocked": sum(
                        1 for row in cold_rows if row["status"] == "blocked"
                    ),
                },
            }
        )

    cold_volumes = [row for row in volume_rows if row["lane"] == "cold"]
    summary = {
        "as_of": decision_date.isoformat(),
        "window": {"from": WINDOW[0].isoformat(), "until": WINDOW[1].isoformat()},
        "consumers": len(consumers),
        "cold_volumes": len(cold_volumes),
        "hot_volumes": len(volume_rows) - len(cold_volumes),
        "verdicts": {
            key: sum(1 for row in consumers if row["verdict"] == key)
            for key in ("retire", "partial", "insufficient", "blocked")
        },
        "cold_verified": sum(1 for row in cold_volumes if row["status"] == "verified"),
        "cold_blocked": sum(1 for row in cold_volumes if row["status"] == "blocked"),
        "bytes_read": billed.total,
        "bytes_by_source": dict(billed.by_source),
        "all_archive_bytes": sum(
            meta.compressed_size for meta in catalog.volumes.values()
        ),
        "reused_volumes": reused,
        "cold_read_volumes": sum(1 for row in volume_rows if row["cold_read"]),
        "checkpoint": str(checkpoint_path),
    }
    return {
        "summary": summary,
        "sdk": {
            "compat": "cloudevents.v1 compatibility namespace (previous SDK API surface)",
            "core": "cloudevents.core (v2 API surface)",
        },
        "consumers": consumers,
        "volumes": volume_rows,
        "hidden_dependencies": findings,
        "receipt_count": len(core),
    }


def _verdict(
    *,
    retirable: list[coverage.Interval],
    revoked: list[coverage.Interval],
    never: list[coverage.Interval],
    issues: list[dict[str, str]],
    cold_rows: list[dict[str, Any]],
) -> str:
    if issues:
        return "insufficient"
    if not retirable:
        if never:
            return "insufficient"
        if revoked:
            return "partial"
        return "blocked"
    if never:
        return "insufficient"
    if revoked or any(row["status"] != "verified" for row in cold_rows):
        return "partial"
    # A verified retirable span with a localised blocker (hidden dependency or
    # damaged volume) is only partially retirable, never a clean retirement.
    retirable_days = sum((b - a).days + 1 for a, b in retirable)
    window_days = (WINDOW[1] - WINDOW[0]).days + 1
    if retirable_days < window_days:
        return "partial"
    return "retire"


def write_determination(report: dict[str, Any], path: Path | str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
