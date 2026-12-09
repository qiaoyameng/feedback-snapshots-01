"""Exact one-to-one pairing of temperature and return-rate observations.

The objectives, in order, are:

1. maximise the number of valid, distinct paired points per station;
2. among those, minimise the total measurement-time deviation
   ``sum(|t_temperature - t_return_rate|)``;
3. among all equally compliant candidates, detect when they imply different
   conclusions (Pearson correlation) and surface both witness tables.

One observation may be used at most once.  This is the whole point of the
diagnostic: the old report reused a temperature point when tolerance
windows overlapped, which changes the correlation.
"""

import math
from dataclasses import dataclass
from typing import Dict, FrozenSet, List, Optional, Sequence, Tuple

from .model import Observation

PairKey = Tuple[str, str]  # (temperature receipt, return receipt)


@dataclass(frozen=True)
class Pair:
    temperature: Observation
    return_rate: Observation

    @property
    def delta_ms(self) -> int:
        assert self.temperature.timestamp_ms is not None
        assert self.return_rate.timestamp_ms is not None
        return abs(self.temperature.timestamp_ms - self.return_rate.timestamp_ms)

    @property
    def delta_s(self) -> float:
        return self.delta_ms / 1000.0

    def key(self) -> PairKey:
        return (self.temperature.receipt, self.return_rate.receipt)

    def as_detail(self) -> Dict:
        return {
            "temperature_receipt": self.temperature.receipt,
            "temperature_metric": self.temperature.metric,
            "temperature_time_s": self.temperature.timestamp_s,
            "temperature_value": self.temperature.value,
            "temperature_value_text": self.temperature.value_text,
            "temperature_source": self.temperature.source_path,
            "temperature_line": self.temperature.line_no,
            "return_receipt": self.return_rate.receipt,
            "return_metric": self.return_rate.metric,
            "return_time_s": self.return_rate.timestamp_s,
            "return_value": self.return_rate.value,
            "return_value_text": self.return_rate.value_text,
            "return_source": self.return_rate.source_path,
            "return_line": self.return_rate.line_no,
            "delta_s": round(self.delta_s, 9),
        }


@dataclass
class Matching:
    pairs: List[Pair]

    @property
    def count(self) -> int:
        return len(self.pairs)

    @property
    def total_deviation_s(self) -> float:
        return sum(p.delta_s for p in self.pairs)

    @property
    def total_deviation_ms(self) -> int:
        return sum(p.delta_ms for p in self.pairs)

    def signature(self) -> FrozenSet[PairKey]:
        return frozenset(p.key() for p in self.pairs)

    def sorted_pairs(self) -> List[Pair]:
        return sorted(self.pairs, key=lambda p: (
            p.temperature.timestamp_ms or 0, p.temperature.receipt,
            p.return_rate.receipt))

    def correlation(self) -> Optional[float]:
        xs = [p.temperature.value for p in self.sorted_pairs()]
        ys = [p.return_rate.value for p in self.sorted_pairs()]
        return pearson(xs, ys)

    def detail(self) -> List[Dict]:
        return [p.as_detail() for p in self.sorted_pairs()]

    def receipt_trace(self) -> List[Dict]:
        return [
            {"pair": i + 1,
             "temperature_receipt": p.temperature.receipt,
             "return_receipt": p.return_rate.receipt,
             "temperature_value": p.temperature.value,
             "return_value": p.return_rate.value}
            for i, p in enumerate(self.sorted_pairs())
        ]


def pearson(xs: Sequence[Optional[float]], ys: Sequence[Optional[float]]) -> Optional[float]:
    """Pearson correlation with no imputation and no silent coercion."""
    if len(xs) < 2 or len(ys) < 2 or len(xs) != len(ys):
        return None
    if any(v is None or math.isnan(v) or math.isinf(v) for v in xs + ys):
        return None
    mx = sum(xs) / len(xs)
    my = sum(ys) / len(ys)
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    vx = sum((x - mx) ** 2 for x in xs)
    vy = sum((y - my) ** 2 for y in ys)
    if vx == 0 or vy == 0:
        return None
    return cov / math.sqrt(vx * vy)


class _Flow:
    """Small successive-shortest-path min-cost max-flow (integer costs)."""

    def __init__(self, n: int) -> None:
        self.n = n
        self.edges: List[List[int]] = [[] for _ in range(n)]
        self.to: List[int] = []
        self.cap: List[int] = []
        self.cost: List[int] = []

    def add(self, u: int, v: int, cap: int, cost: int) -> int:
        idx = len(self.to)
        self.to += [v, u]
        self.cap += [cap, 0]
        self.cost += [cost, -cost]
        self.edges[u].append(idx)
        self.edges[v].append(idx + 1)
        return idx

    def costs_by_flow(self, source: int, sink: int) -> List[int]:
        """Return cost[k] = min cost for exactly k units, k=0..flow."""
        n = self.n
        result = [0]
        total_cost = 0
        while True:
            dist = [None] * n
            in_queue = [False] * n
            prev = [-1] * n
            prev_edge = [-1] * n
            dist[source] = 0
            queue = [source]
            in_queue[source] = True
            while queue:
                u = queue.pop(0)
                in_queue[u] = False
                for e in self.edges[u]:
                    if self.cap[e] <= 0:
                        continue
                    v = self.to[e]
                    nd = dist[u] + self.cost[e]
                    if dist[v] is None or nd < dist[v]:
                        dist[v] = nd
                        prev[v] = u
                        prev_edge[v] = e
                        if not in_queue[v]:
                            queue.append(v)
                            in_queue[v] = True
            if dist[sink] is None:
                return result
            # Augment one unit along the shortest path.
            v = sink
            while v != source:
                e = prev_edge[v]
                self.cap[e] -= 1
                self.cap[e ^ 1] += 1
                v = prev[v]
            total_cost += dist[sink]
            result.append(total_cost)


def _graph(temps: Sequence[Observation], rrs: Sequence[Observation],
           tolerance_ms: int) -> Tuple[_Flow, List[int], List[int], int, int]:
    t_nodes = list(range(1, 1 + len(temps)))
    r_nodes = list(range(1 + len(temps), 1 + len(temps) + len(rrs)))
    source = 0
    sink = len(temps) + len(rrs) + 1
    g = _Flow(sink + 1)
    for node in t_nodes:
        g.add(source, node, 1, 0)
    for node in r_nodes:
        g.add(node, sink, 1, 0)
    for ti, t in enumerate(temps):
        for ri, r in enumerate(rrs):
            delta = abs(t.timestamp_ms - r.timestamp_ms)  # type: ignore[operator]
            if delta <= tolerance_ms:
                g.add(t_nodes[ti], r_nodes[ri], 1, delta)
    return g, t_nodes, r_nodes, source, sink


def _matching_from_pairs(pairs: Sequence[Pair]) -> Matching:
    return Matching(sorted(pairs, key=lambda p: (
        p.temperature.timestamp_ms or 0, p.temperature.receipt,
        p.return_rate.receipt)))


def enumerate_optimal(
    temps: Sequence[Observation],
    rrs: Sequence[Observation],
    tolerance_s: float,
    max_nodes: int = 2_000_000,
    max_solutions: int = 500,
) -> Tuple[List[Matching], Dict]:
    """Enumerate distinct max-cardinality, min-deviation matchings.

    Returns (matchings, meta) where meta records whether enumeration was
    exhaustive.  Observations with no timestamp or no reading must be filtered
    by the caller; a defensive check here refuses them.
    """
    temps = sorted([t for t in temps if t.has_measurement_time and t.has_reading],
                   key=lambda o: (o.timestamp_ms, o.receipt))
    rrs = sorted([r for r in rrs if r.has_measurement_time and r.has_reading],
                 key=lambda o: (o.timestamp_ms, o.receipt))
    tolerance_ms = int(round(tolerance_s * 1000))
    meta = {
        "tolerance_s": tolerance_s,
        "temperature_candidates": len(temps),
        "return_candidates": len(rrs),
        "best_count": 0,
        "best_cost_ms": 0,
        "exhaustive": True,
        "nodes_visited": 0,
        "solutions_found": 0,
        "enumeration_capped": False,
        "solution_cap_hit": False,
    }
    if not temps or not rrs:
        return [], meta

    g, _, _, source, sink = _graph(temps, rrs, tolerance_ms)
    per_flow = g.costs_by_flow(source, sink)
    best_count = len(per_flow) - 1
    best_cost = per_flow[-1]
    meta["best_count"] = best_count
    meta["best_cost_ms"] = best_cost

    # Rebuild a pristine graph for brute-force enumeration; the flow above
    # mutated capacities.
    # (Enumeration operates on the edge relation, not the flow network.)
    edges: List[List[int]] = []
    for t in temps:
        row = []
        for ri, r in enumerate(rrs):
            delta = abs(t.timestamp_ms - r.timestamp_ms)  # type: ignore[operator]
            if delta <= tolerance_ms:
                row.append(ri)
        edges.append(row)

    solutions: Dict[FrozenSet[PairKey], Matching] = {}
    nodes = [0]
    stop = [False]

    def dfs(i: int, used: List[bool], current: List[Pair], cost: int) -> None:
        if stop[0]:
            return
        nodes[0] += 1
        if nodes[0] > max_nodes:
            meta["exhaustive"] = False
            meta["enumeration_capped"] = True
            stop[0] = True
            return
        if cost > best_cost:
            return
        if len(current) + (len(temps) - i) < best_count:
            return
        if i == len(temps):
            if len(current) == best_count and cost == best_cost:
                m = _matching_from_pairs(current)
                sig = m.signature()
                if sig not in solutions:
                    if len(solutions) >= max_solutions:
                        meta["exhaustive"] = False
                        meta["solution_cap_hit"] = True
                        return
                    solutions[sig] = m
            return
        # Skip this temperature observation.
        dfs(i + 1, used, current, cost)
        # Pair it with an unused return observation within tolerance.
        for ri in edges[i]:
            if used[ri]:
                continue
            r = rrs[ri]
            t = temps[i]
            delta = abs(t.timestamp_ms - r.timestamp_ms)  # type: ignore[operator]
            used[ri] = True
            current.append(Pair(temperature=t, return_rate=r))
            dfs(i + 1, used, current, cost + delta)
            current.pop()
            used[ri] = False

    dfs(0, [False] * len(rrs), [], 0)
    meta["nodes_visited"] = nodes[0]
    meta["solutions_found"] = len(solutions)
    ordered = sorted(solutions.values(),
                     key=lambda m: [p.key() for p in m.sorted_pairs()])
    return ordered, meta


def conclusions_match(a: Optional[float], b: Optional[float], eps: float = 1e-9) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return abs(a - b) <= eps
