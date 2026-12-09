"""Build deterministic sealed captures for the replay diagnostic.

Run:
    .venv/bin/python tools/scrape_pair_diag/fixtures/build_fixtures.py OUTDIR

Produces:
    worked-example.tar          the reference sealed capture
    worked-example-shuffled.tar identical logical content, different physical
                                member order and line order
    worked-example-reference.json  report of the reference capture

The exposition text is real Prometheus text format and is parsed by
``prometheus_client.parser``; timestamps are the sample timestamp field in
milliseconds.
"""

import hashlib
import io
import json
import os
import sys
import tarfile
from typing import Dict, List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
TOOLS = os.path.join(ROOT, "tools")
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

from scrape_pair_diag.capture import load_capture  # noqa: E402
from scrape_pair_diag.report import analyze_capture, report_digest  # noqa: E402

# Each member is (file name, station, scrape_time_ms, exposition lines).
# A line is (metric, receipt, value_text, timestamp_ms_or_None).
Members = List[Tuple[str, str, int, List[Tuple[str, str, str, object]]]]


def _render(lines) -> str:
    out = []
    for metric, receipt, value_text, ts in lines:
        labels = f'station="{_station}",receipt="{receipt}"'
        stamp = "" if ts is None else f" {int(round(ts))}"
        out.append(f"{metric}{{{labels}}} {value_text}{stamp}")
    return "\n".join(out) + "\n"


def _tap(lines, metric, receipt, value, ts):
    return (metric, receipt, value, ts)


def build_members() -> Members:
    temp = "device_temperature_celsius"
    rr = "item_return_rate"

    # 1. Equivalence station: 10, 12 measured on one table, 11, 13 on the
    #    other, tolerance 1.  All four can pair, but a second independent
    #    retest temperature at 10 with a different reading creates two equally
    #    compliant 3-pair candidates whose correlations differ.
    equivalence = [
        (temp, "T-A10", "20.0", 10000),
        (temp, "T-B10", "21.0", 10000),
        (temp, "T-C12", "24.0", 12000),
        (temp, "T-D14", "30.0", 14000),
        (rr, "R-A11", "50.0", 11000),
        (rr, "R-B13", "60.0", 13000),
        (rr, "R-C15", "70.0", 15000),
    ]

    # 1b. The literal two-point window: temperatures at 10 and 12, return
    #     points at 11 and 13, tolerance 1.  Only pairing all four preserves
    #     both actual observations; consuming one temperature twice loses an
    #     observation.
    two_point = [
        (temp, "P-T10", "20.0", 10000),
        (temp, "P-T12", "24.0", 12000),
        (rr, "P-R11", "50.0", 11000),
        (rr, "P-R13", "60.0", 13000),
    ]

    # 2. Greedy trap: nearest-first assigns 10.9 to 11.0 (delta 0.1) and then
    #    loses the second point.  Max cardinality is 2 with total deviation
    #    0.95 s: 10.9 -> 10.0 (0.9) and 11.05 -> 11.0 (0.05).
    greedy = [
        (temp, "G-10", "18.0", 10000),
        (temp, "G-11", "22.0", 11000),
        (rr, "GR-109", "40.0", 10900),
        (rr, "GR-1105", "44.0", 11050),
    ]

    # 3. Overlapping windows: the legacy report reuses T-O10 for both return
    #    points because 11.0 is equidistant from 10.0 and 12.0 and the lexical
    #    tie-break picks 10.0 twice.
    overlap = [
        (temp, "T-O10", "20.0", 10000),
        (temp, "T-O12", "24.0", 12000),
        (rr, "R-O10", "50.0", 10000),
        (rr, "R-O11", "55.0", 11000),
    ]

    # 4. Gap station: no return-rate samples at all -> zero valid pairs.
    gap = [
        (temp, "T-X10", "19.0", 10000),
        (temp, "T-X12", "23.0", 12000),
    ]

    # 5. Window-only evidence: values visible in the scrape window but with no
    #    device measurement timestamp, and one sample whose reading is NaN.
    window = [
        (temp, "W-NOTS", "22.5", None),
        (rr, "W-NAN", "NaN", 20000),
        (rr, "W-OK", "48.0", 19000),
    ]

    # 6. Cross-station isolation: station A has a NaN reading at 10; station B
    #    has a real reading at 10.  A must stay pending; B's value is not
    #    imported into A.
    cross_a = [
        (temp, "XA-NAN", "NaN", 10000),
        (rr, "XA-R11", "47.0", 11000),
    ]
    cross_b = [
        (temp, "XB-T10", "23.0", 10000),
        (rr, "XB-R11", "52.0", 11000),
    ]

    return [
        ("equivalence.prom", "equivalence", 300000, equivalence),
        ("two_point.prom", "two_point", 300000, two_point),
        ("greedy_gap.prom", "greedy_gap", 300000, greedy),
        ("overlap_reuse.prom", "overlap_reuse", 300000, overlap),
        ("gap.prom", "gap", 300000, gap),
        ("window_only.prom", "window_only", 300000, window),
        ("cross_station_a.prom", "cross_station_a", 300000, cross_a),
        ("cross_station_b.prom", "cross_station_b", 300000, cross_b),
    ]


def _normalise(members: Members) -> List[Dict]:
    out = []
    for name, station, scrape, lines in members:
        body = []
        for metric, receipt, value, ts in lines:
            body.append({
                "metric": metric,
                "receipt": receipt,
                "value_text": value,
                "timestamp_ms": ts,
            })
        out.append({
            "name": name,
            "station": station,
            "scrape_time_ms": scrape,
            "lines": body,
        })
    return out


def _render_member(name_station, lines_with_station) -> str:
    global _station
    _station = name_station
    return _render(lines_with_station)


def _member_text(station: str, lines) -> str:
    out = []
    for metric, receipt, value_text, ts in lines:
        labels = f'station="{station}",receipt="{receipt}"'
        stamp = "" if ts is None else f" {int(round(ts))}"
        out.append(f"{metric}{{{labels}}} {value_text}{stamp}")
    return "\n".join(out) + "\n"


def write_capture(path: str, normalised: List[Dict], order: List[int],
                  shuffle_lines: bool = False, mtime: int = 1_700_000_000,
                  capture_id: str = "SEALED-WORKED-EXAMPLE",
                  sealed_utc: str = "2026-12-10T00:00:00Z",
                  history: Optional[Dict] = None) -> str:
    archive = tarfile.open(path, "w")
    manifest = {
        "capture_id": capture_id,
        "sealed_utc": sealed_utc,
        "tolerance_s": 1.0,
        "diagnostic_version": "v1",
        "members": [
            {"name": normalised[i]["name"],
             "station": normalised[i]["station"],
             "scrape_time_ms": normalised[i]["scrape_time_ms"]}
            for i in order
        ],
    }
    if history is not None:
        manifest["history"] = history
    members_to_write = [("manifest.json", json.dumps(
        manifest, indent=2, sort_keys=True))]

    for i in order:
        entry = normalised[i]
        lines = entry["lines"]
        if shuffle_lines:
            lines = list(reversed(lines))
        text = _member_text(entry["station"], [
            (l["metric"], l["receipt"], l["value_text"], l["timestamp_ms"])
            for l in lines
        ])
        members_to_write.append((entry["name"], text))

    for name, text in members_to_write:
        info = tarfile.TarInfo(name)
        data = text.encode("utf-8")
        info.size = len(data)
        info.mtime = mtime
        info.mode = 0o644
        info.uid = 0
        info.gid = 0
        info.uname = ""
        info.gname = ""
        archive.addfile(info, io.BytesIO(data))
    archive.close()
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def build(outdir: str) -> Dict:
    os.makedirs(outdir, exist_ok=True)
    normalised = _normalise(build_members())
    names = [m["name"] for m in normalised]

    ref_path = os.path.join(outdir, "worked-example.tar")
    write_capture(ref_path, normalised, order=list(range(len(normalised))))

    shuffled_path = os.path.join(outdir, "worked-example-shuffled.tar")
    write_capture(shuffled_path, normalised,
                  order=list(reversed(range(len(normalised)))), shuffle_lines=True)

    capture = load_capture(ref_path)
    report = analyze_capture(capture, tolerance_s=1.0)
    reference = os.path.join(outdir, "worked-example-reference.json")
    with open(reference, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, sort_keys=True)
        fh.write("\n")

    # Window-closed follow-up: the *same* sealed original is re-issued under a
    # later wall-clock seal with the original version and tolerance recorded in
    # its manifest.  Replaying it must reproduce the original conclusions.
    history_path = os.path.join(outdir, "worked-example-history.tar")
    original = report_digest(report)
    history = {
        "origin_capture_id": report["capture"]["capture_id"],
        "origin_sha256": report["capture"]["sha256"],
        "origin_diagnostic_version": report["capture"]["diagnostic_version"],
        "origin_tolerance_s": report["tolerance_s"],
        "origin_report_digest": original,
        "window_closed_utc": "2026-12-20T00:00:00Z",
        "note": "historical material re-run under the original version",
    }
    write_capture(history_path, normalised, order=list(range(len(normalised))),
                  mtime=1_800_000_000, capture_id="SEALED-HISTORY-REISSUE",
                  sealed_utc="2026-12-20T00:00:00Z", history=history)
    history_capture = load_capture(history_path)
    history_report = analyze_capture(history_capture)
    assert report_digest(history_report) == original, (
        "history re-issue changed the conclusion digest")

    digest = report_digest(report)
    with open(os.path.join(outdir, "worked-example-reference.digest"),
              "w", encoding="utf-8") as fh:
        fh.write(digest + "\n")
    return {
        "reference": ref_path,
        "shuffled": shuffled_path,
        "history": history_path,
        "json": reference,
        "digest": digest,
        "history_digest": report_digest(history_report),
        "members": names,
    }


if __name__ == "__main__":
    outdir = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "sealed")
    result = build(outdir)
    print(json.dumps(result, indent=2))
