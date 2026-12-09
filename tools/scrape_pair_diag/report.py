"""Assemble the diagnostic report and its order-invariant witness."""

import hashlib
import json
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .analyze import (
    StationDiagnostic, analyze_station, analyze_twins_and_identity, unpaired_reason,
)
from .capture import Capture
from .legacy import distortion_locations, run_legacy
from .matching import Matching, conclusions_match, pearson
from .model import Observation, SOURCES


def _stable_digest(payload) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def witness_for(matching: Matching, station_observations: List[Observation]) -> Dict:
    """An order-independent witness for one pairing candidate.

    Coverage counts how many eligible observations (timestamp + reading) are
    consumed by the pairs, so a replayed capture can prove nothing was silently
    dropped.
    """
    pairs = matching.sorted_pairs()
    covered = []
    for p in pairs:
        covered.append({
            "temperature": p.temperature.logical(),
            "return_rate": p.return_rate.logical(),
            "delta_ms": p.delta_ms,
        })
    eligible = [o.logical() for o in station_observations
                if o.has_measurement_time and o.has_reading]
    coverage = (2 * len(pairs)) / len(eligible) if eligible else 0.0
    payload = {
        "pairs": covered,
        "count": len(pairs),
        "total_deviation_ms": matching.total_deviation_ms,
        "eligible_observations": len(eligible),
        "coverage": round(coverage, 9),
    }
    digest = _stable_digest(payload)
    return {
        "count": len(pairs),
        "total_deviation_s": round(matching.total_deviation_s, 9),
        "total_deviation_ms": matching.total_deviation_ms,
        "covered_observations": 2 * len(pairs),
        "eligible_observations": len(eligible),
        "coverage": round(coverage, 9),
        "digest": digest,
    }


def _coefficient_trace(candidate) -> List[Dict]:
    """The receipts that produced the reported coefficient, recomputed here."""
    if candidate is None:
        return []
    matching = candidate.matching
    trace = []
    for p in matching.sorted_pairs():
        trace.append({
            "receipt": p.temperature.receipt,
            "counterpart_receipt": p.return_rate.receipt,
            "temperature_value": p.temperature.value,
            "return_value": p.return_rate.value,
        })
    recomputed = pearson([r["temperature_value"] for r in trace],
                         [r["return_value"] for r in trace])
    assert conclusions_match(recomputed, candidate.correlation), (
        "coefficient does not trace back to the listed receipts")
    return trace


def duplicate_identities(observations: List[Observation]) -> List[Dict]:
    """Flag repeated (station, source, receipt) identities.

    A sealed scrape should carry each sample identity once per station.  A
    repeat is surfaced as validation evidence rather than silently merged,
    because it would make receipt-based tracing ambiguous.
    """
    seen: Dict[Tuple[str, str, str], List[Observation]] = {}
    for obs in observations:
        seen.setdefault(obs.canonical_key(), []).append(obs)
    out = []
    for (station, source, receipt), obs_list in sorted(seen.items()):
        if len(obs_list) < 2:
            continue
        out.append({
            "station": station,
            "source": source,
            "receipt": receipt,
            "occurrences": [o.evidence_row() for o in obs_list],
        })
    return out


def _group_station_observations(capture: Capture) -> Dict[str, Dict[str, List[Observation]]]:
    grouped: Dict[str, Dict[str, List[Observation]]] = {}
    for obs in capture.observations:
        grouped.setdefault(obs.station, {src: [] for src in SOURCES})[obs.source].append(obs)
    return grouped


def _has_counterpart(station: str, obs: Observation,
                     sources: Dict[str, List[Observation]]) -> bool:
    other = "return_rate" if obs.source == "temperature" else "temperature"
    return any(o.has_measurement_time and o.has_reading for o in sources.get(other, []))


def _used_in_any_candidate(diag: StationDiagnostic, obs: Observation) -> bool:
    field_name = ("temperature_receipt" if obs.source == "temperature"
                  else "return_receipt")
    return any(obs.receipt in {row[field_name] for row in cand.matching.receipt_trace()}
               for cand in diag.candidates)


def _pending_evidence(station: str, observations: List[Observation]) -> List[Dict]:
    rows = []
    for obs in sorted(observations, key=lambda o: (o.source, o.receipt)):
        reasons = []
        if not obs.has_measurement_time:
            reasons.append("no measurement timestamp; visible only at scrape time")
        if not obs.has_reading:
            reasons.append("no reading value")
        if reasons:
            row = obs.evidence_row()
            row["pending_reasons"] = reasons
            row["treatment"] = "held out of pairing; never imputed from another station"
            rows.append(row)
    return rows


def analyze_capture(capture: Capture, tolerance_s: Optional[float] = None,
                    version: str = "v1") -> Dict:
    manifest = dict(capture.manifest)
    if tolerance_s is None:
        tolerance_s = float(manifest.get("tolerance_s", 1.0))
    grouped = _group_station_observations(capture)
    stations = sorted(grouped)
    station_reports = []
    for station in stations:
        sources = grouped[station]
        diag = analyze_station(
            station,
            sources.get("temperature", []),
            sources.get("return_rate", []),
            tolerance_s,
        )
        candidates = []
        station_observations = sources.get("temperature", []) + sources.get("return_rate", [])
        for c in diag.candidates:
            candidates.append({
                "index": c.index,
                "correlation": c.correlation,
                "validation_receipts": [
                    (r["receipt"], r["counterpart_receipt"])
                    for r in _coefficient_trace(c)
                ],
                "witness": witness_for(c.matching, station_observations),
                "detail": c.matching.detail(),
                "receipt_trace": c.matching.receipt_trace(),
            })

        legacy = run_legacy(
            sources.get("temperature", []),
            sources.get("return_rate", []),
            tolerance_s,
        )
        genuine_pairs = diag.best.matching.pairs if diag.best else []

        station_reports.append({
            "station": station,
            "duplicate_identities": duplicate_identities(station_observations),
            "tolerance_s": tolerance_s,
            "valid_pair_count": diag.valid_pair_count,
            "total_deviation_s": round(diag.total_deviation_s, 9),
            "candidate_count": len(candidates),
            "validation_receipts": [
                (r["receipt"], r["counterpart_receipt"])
                for r in _coefficient_trace(diag.best)
            ] if diag.best else [],
            "ambiguous": diag.ambiguous,
            "significant_ambiguity": diag.significant_ambiguity,
            "ambiguity_reason": diag.ambiguity_reason,
            "enumeration": diag.meta,
            "candidates": candidates,
            "independent_retests": analyze_twins_and_identity(diag, station_observations),
            "unpaired": [
                {**obs.evidence_row(),
                 "reason": unpaired_reason(
                     obs,
                     _has_counterpart(station, obs, sources),
                     _used_in_any_candidate(diag, obs))}
                for obs in sorted(diag.unpaired, key=lambda o: (o.source, o.receipt))
            ],            "pending_evidence": _pending_evidence(station, station_observations),
            "legacy": {
                "input": {
                    "temperature": [o.evidence_row() for o in sources.get("temperature", [])],
                    "return_rate": [o.evidence_row() for o in sources.get("return_rate", [])],
                },
                "pair_count": legacy.count,
                "total_deviation_s": round(legacy.total_deviation_s, 9),
                "correlation": legacy.correlation,
                "duplicate_temperature_receipts": legacy.duplicate_receipts,
                "pairs": [p.as_detail() for p in legacy.pairs],
                "unused_temperature": [o.evidence_row() for o in legacy.unused_temperature],
                "unmatched_return": [o.evidence_row() for o in legacy.unmatched_return],
                "distortion_locations": distortion_locations(legacy, genuine_pairs),
            },
            "genuine": {
                "pair_count": len(genuine_pairs),
                "correlation": diag.best.correlation if diag.best else None,
                "detail": diag.best.matching.detail() if diag.best else [],
                "witness": witness_for(diag.best.matching, station_observations) if diag.best else None,
            },
        })

    return {
        "capture": {
            "path": capture.path,
            "sha256": capture.sha256,
            "files": capture.files,
            "capture_id": manifest.get("capture_id"),
            "sealed_utc": manifest.get("sealed_utc"),
            "diagnostic_version": manifest.get("diagnostic_version", version),
            "tolerance_s": manifest.get("tolerance_s"),
            "errors": capture.errors,
        },
        "tolerance_s": tolerance_s,
        "stations": station_reports,
        "totals": _totals(station_reports),
    }


def _totals(station_reports: List[Dict]) -> Dict:
    return {
        "valid_pair_count": sum(s["valid_pair_count"] for s in station_reports),
        "total_deviation_s": round(sum(s["total_deviation_s"] for s in station_reports), 9),
        "ambiguous_stations": [s["station"] for s in station_reports if s["ambiguous"]],
        "significant_ambiguity_stations": [
            s["station"] for s in station_reports if s["significant_ambiguity"]],
        "stations_with_pending_evidence": [
            s["station"] for s in station_reports if s["pending_evidence"]],
    }


def report_digest(report: Dict) -> str:
    """Digest of the conclusion-bearing content, ignoring file paths.

    Physical member order and line order do not enter this payload, so a
    shuffled re-send of the same sealed scrape must reproduce it bit-for-bit.
    """
    payload = []
    for station in report["stations"]:
        payload.append({
            "station": station["station"],
            "valid_pair_count": station["valid_pair_count"],
            "total_deviation_s": station["total_deviation_s"],
            "eligible": station["enumeration"].get("temperature_candidates", 0)
                        + station["enumeration"].get("return_candidates", 0),
            "candidates": [
                {"correlation": c["correlation"], "witness": c["witness"]["digest"],
                 "receipts": [list(r) for r in c["validation_receipts"]]}
                for c in station["candidates"]
            ],
            "pending_evidence": sorted(
                (r["station"], r["source"], r["receipt"], r["metric"],
                 r["value_text"], r["measurement_time_s"], r["scrape_time_s"],
                 tuple(r["pending_reasons"]))
                for r in station["pending_evidence"]),
            "unpaired": sorted(
                (u["station"], u["source"], u["receipt"], u["value_text"],
                 u["measurement_time_s"], u["reason"])
                for u in station["unpaired"]),
            "independent_retests": sorted(
                (g["station"], g["source"], g["measurement_time_s"],
                 tuple(sorted((o["receipt"], o["value_text"],
                               tuple(o["used_by_candidates"]))
                              for o in g["observations"])))
                for g in station["independent_retests"]),
        })
    return _stable_digest(payload)
