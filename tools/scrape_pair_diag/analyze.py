"""Per-station diagnostic: valid pairs, ambiguity, evidence, legacy distortion."""

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .matching import Matching, conclusions_match, enumerate_optimal
from .model import Observation


@dataclass
class CandidateOutcome:
    index: int
    matching: Matching
    correlation: Optional[float]


@dataclass
class StationDiagnostic:
    station: str
    tolerance_s: float
    candidates: List[CandidateOutcome] = field(default_factory=list)
    meta: Dict = field(default_factory=dict)
    unpaired: List[Observation] = field(default_factory=list)
    ambiguous: bool = False
    ambiguity_reason: Optional[str] = None
    significant_ambiguity: bool = False

    @property
    def best(self) -> Optional[CandidateOutcome]:
        return self.candidates[0] if self.candidates else None

    @property
    def valid_pair_count(self) -> int:
        return self.best.matching.count if self.best else 0

    @property
    def total_deviation_s(self) -> float:
        return self.best.matching.total_deviation_s if self.best else 0.0


def _classify_unpaired(observations: List[Observation], paired_receipts: Dict[str, set]) -> List[Observation]:
    out = []
    for obs in observations:
        if obs.receipt in paired_receipts.get(obs.source, set()):
            continue
        out.append(obs)
    return out


def unpaired_reason(obs: Observation, counterpart_present: bool,
                    used_in_other_candidate: bool = False) -> str:
    if not obs.has_measurement_time:
        return "no measurement timestamp"
    if not obs.has_reading:
        return "no finite reading"
    if used_in_other_candidate:
        return "used by another equally compliant candidate; not selected here"
    if not counterpart_present:
        return "no usable counterpart observation at this station"
    return "outside tolerance or outbid by a higher-cardinality pairing"


def analyze_station(
    station: str,
    temperature: List[Observation],
    return_rate: List[Observation],
    tolerance_s: float,
) -> StationDiagnostic:
    diag = StationDiagnostic(station=station, tolerance_s=tolerance_s)
    candidates, meta = enumerate_optimal(temperature, return_rate, tolerance_s)
    diag.meta = meta
    for idx, matching in enumerate(candidates):
        diag.candidates.append(CandidateOutcome(
            index=idx,
            matching=matching,
            correlation=matching.correlation(),
        ))

    paired_temp = set()
    paired_rr = set()
    if diag.candidates:
        for p in diag.best.matching.pairs:
            paired_temp.add(p.temperature.receipt)
            paired_rr.add(p.return_rate.receipt)
    diag.unpaired = _classify_unpaired(
        temperature, {"temperature": paired_temp, "return_rate": paired_rr})
    diag.unpaired += _classify_unpaired(
        return_rate, {"temperature": paired_temp, "return_rate": paired_rr})

    sigs = {c.matching.signature() for c in diag.candidates}
    if len(sigs) > 1:
        diag.ambiguous = True
        diag.ambiguity_reason = (
            "multiple distinct pairings reach the same pair count and total "
            "measurement-time deviation")
        correlations = [c.correlation for c in diag.candidates]
        differ = False
        for i in range(len(correlations)):
            for j in range(i + 1, len(correlations)):
                if not conclusions_match(correlations[i], correlations[j]):
                    differ = True
        diag.significant_ambiguity = differ
    return diag


def analyze_twins_and_identity(diag: StationDiagnostic,
                               observations: List[Observation]) -> List[Dict]:
    """Report independent retests that share a time but differ in reading.

    Two observations at the same timestamp with different values are genuine
    independent retests, not duplicates; they remain distinct candidates.  Each
    group records which candidate(s) each observation appears in, so a reader
    can see exactly which retest was chosen where.
    """
    time_map: Dict[Tuple[str, int], List[Observation]] = {}
    for obs in observations:
        if not obs.has_measurement_time or not obs.has_reading:
            continue
        time_map.setdefault((obs.source, obs.timestamp_ms), []).append(obs)
    groups = []
    for (source, ts), obs_list in sorted(time_map.items()):
        unique = {o.receipt: o for o in obs_list}
        if len(unique) < 2:
            continue
        values = {o.value for o in unique.values()}
        if len(values) < 2:
            continue
        rows = []
        for obs in sorted(unique.values(), key=lambda o: o.receipt):
            row = obs.evidence_row()
            row["used_by_candidates"] = []
            for cand in diag.candidates:
                for idx, p in enumerate(cand.matching.sorted_pairs()):
                    picked = (p.temperature if obs.source == "temperature"
                              else p.return_rate)
                    if picked.receipt == obs.receipt:
                        row["used_by_candidates"].append(cand.index)
                        break
            rows.append(row)
        groups.append({
            "station": diag.station,
            "source": source,
            "measurement_time_s": ts / 1000.0,
            "note": "independent retests share a timestamp and differ in reading",
            "observations": rows,
        })
    return groups
