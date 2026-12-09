"""Reconstruct the legacy report and locate its distortion.

The legacy report matched each return-rate point to its nearest temperature
point inside the tolerance window and allowed the same temperature point to
serve more than once when windows overlapped.  That is the defect the
diagnostic must expose: a reused temperature observation makes the correlation
depend on an observation count that does not exist.

This module reproduces that algorithm against the same parsed observations so
the report can show, side by side, the legacy input, the genuine one-to-one
pairing, and exactly where they diverge.
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .matching import Pair, pearson
from .model import Observation


@dataclass
class LegacyPair:
    temperature: Observation
    return_rate: Observation
    delta_ms: int
    reused: bool

    def as_detail(self) -> Dict:
        return {
            "temperature_receipt": self.temperature.receipt,
            "temperature_time_s": self.temperature.timestamp_s,
            "temperature_value": self.temperature.value,
            "return_receipt": self.return_rate.receipt,
            "return_time_s": self.return_rate.timestamp_s,
            "return_value": self.return_rate.value,
            "delta_s": round(self.delta_ms / 1000.0, 9),
            "temperature_reused": self.reused,
        }


@dataclass
class LegacyResult:
    pairs: List[LegacyPair] = field(default_factory=list)
    duplicate_receipts: List[str] = field(default_factory=list)
    unused_temperature: List[Observation] = field(default_factory=list)
    unmatched_return: List[Observation] = field(default_factory=list)
    correlation: Optional[float] = None
    total_deviation_s: float = 0.0

    @property
    def count(self) -> int:
        return len(self.pairs)


def run_legacy(
    temperature: List[Observation],
    return_rate: List[Observation],
    tolerance_s: float,
) -> LegacyResult:
    tol_ms = int(round(tolerance_s * 1000))
    temps = sorted([o for o in temperature if o.has_measurement_time and o.has_reading],
                   key=lambda o: (o.timestamp_ms, o.receipt))
    rrs = sorted([o for o in return_rate if o.has_measurement_time and o.has_reading],
                 key=lambda o: (o.timestamp_ms, o.receipt))
    result = LegacyResult()
    usage: Dict[str, int] = {}
    for rr in rrs:
        best: Optional[Tuple[int, Observation]] = None
        for t in temps:
            delta = abs(t.timestamp_ms - rr.timestamp_ms)  # type: ignore[operator]
            if delta > tol_ms:
                continue
            if best is None or delta < best[0] or (
                    delta == best[0] and t.receipt < best[1].receipt):
                best = (delta, t)
        if best is None:
            result.unmatched_return.append(rr)
            continue
        delta, t = best
        result.pairs.append(LegacyPair(
            temperature=t, return_rate=rr, delta_ms=delta,
            reused=usage.get(t.receipt, 0) > 0))
        usage[t.receipt] = usage.get(t.receipt, 0) + 1
    result.duplicate_receipts = [r for r, n in sorted(usage.items()) if n > 1]
    used = {p.temperature.receipt for p in result.pairs}
    result.unused_temperature = [t for t in temps if t.receipt not in used]
    result.total_deviation_s = sum(p.delta_ms / 1000.0 for p in result.pairs)
    result.correlation = pearson(
        [p.temperature.value for p in result.pairs],
        [p.return_rate.value for p in result.pairs],
    )
    return result


def distortion_locations(result: LegacyResult, genuine: List[Pair]) -> List[Dict]:
    """Where does the legacy pairing differ from the genuine one-to-one pairing?

    A distortion is one of:
    * a return observation whose legacy temperature differs from the genuine
      temperature (or has no genuine partner);
    * a temperature observation reused by the legacy report;
    * a genuine pair the legacy report does not reproduce.
    """
    genuine_by_return = {p.return_rate.receipt: p for p in genuine}
    legacy_by_return = {p.return_rate.receipt: p for p in result.pairs}
    out: List[Dict] = []
    for receipt in sorted(set(genuine_by_return) | set(legacy_by_return)):
        g = genuine_by_return.get(receipt)
        l = legacy_by_return.get(receipt)
        if g is None or l is None or g.temperature.receipt != l.temperature.receipt:
            out.append({
                "return_receipt": receipt,
                "genuine_temperature_receipt": g.temperature.receipt if g else None,
                "legacy_temperature_receipt": l.temperature.receipt if l else None,
                "reason": ("legacy reused a temperature point"
                           if l is not None and l.reused else
                           "legacy and genuine pairings disagree"),
            })
    for receipt in result.duplicate_receipts:
        out.append({
            "return_receipt": None,
            "genuine_temperature_receipt": receipt,
            "legacy_temperature_receipt": receipt,
            "reason": "temperature point used more than once by the legacy report",
        })
    return out
