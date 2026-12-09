"""Read sealed scrape originals and extract timestamped Prometheus samples.

The diagnostic uses ``prometheus_client.parser`` -- the same parser that serves
the exposition format -- so the device timestamp (the sample timestamp field)
and the sample identity (metric name + ``station`` / ``receipt`` labels) come
from the actual capture text rather than from copied fields.

A sealed capture is a tar archive containing:

* ``manifest.json`` -- per-file ``capture_id``, ``scrape_time_ms``,
  ``station`` and ``assignment`` metadata, written at seal time;
* one or more ``*.prom`` members of Prometheus exposition text.

The archive bytes are hashed; every observation carries that digest so a
replay can be tied back to the exact original.
"""

import hashlib
import io
import json
import tarfile
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from prometheus_client.parser import text_fd_to_metric_families

from .model import Observation


class CaptureError(Exception):
    pass


@dataclass
class Capture:
    path: str
    sha256: str
    files: List[str] = field(default_factory=list)
    observations: List[Observation] = field(default_factory=list)
    manifest: Dict = field(default_factory=dict)
    errors: List[str] = field(default_factory=list)


def _metric_source(name: str) -> Optional[str]:
    if name.startswith("device_temperature"):
        return "temperature"
    if name.startswith("item_return_rate"):
        return "return_rate"
    return None


def _line_for(text: str, metric: str, receipt: Optional[str]) -> int:
    for idx, line in enumerate(text.splitlines(), start=1):
        if metric in line and (receipt is None or f'receipt="{receipt}"' in line):
            return idx
    return 0


def _raw_value_token(text: str, metric: str, receipt: str) -> str:
    """Return the literal value token exactly as it appeared in the capture."""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if metric not in stripped or f'receipt="{receipt}"' not in stripped:
            continue
        tail = stripped.rsplit("}", 1)[-1].strip()
        tokens = tail.split()
        if tokens:
            return tokens[0]
        # No label block: value follows the metric name.
        rest = stripped[len(metric):].strip()
        return rest.split()[0] if rest.split() else ""
    return ""


def _parse_text(text: str, member_name: str, meta: Dict, capture: Capture) -> None:
    station_hint = meta.get("station")
    capture_id = meta.get("capture_id", "")
    scrape_time_ms = meta.get("scrape_time_ms")
    try:
        families = text_fd_to_metric_families(io.StringIO(text))
    except Exception as exc:
        capture.errors.append(f"{member_name}: parse failure: {exc}")
        return
    for family in families:
        for sample in family.samples:
            source = _metric_source(sample.name)
            if source is None:
                continue
            labels = dict(sample.labels)
            station = labels.get("station") or station_hint
            receipt = labels.get("receipt")
            if station is None:
                capture.errors.append(
                    f"{member_name}: sample {sample.name!r} has no station")
                continue
            if receipt is None:
                capture.errors.append(
                    f"{member_name}: sample {sample.name!r} station {station!r} "
                    "has no receipt")
                continue
            ts_ms: Optional[int] = None
            if sample.timestamp is not None:
                ts_ms = int(round(float(sample.timestamp) * 1000))
            capture.observations.append(Observation(
                source=source,
                station=station,
                receipt=receipt,
                metric=sample.name,
                value=sample.value,
                value_text=_raw_value_token(text, sample.name, receipt),
                timestamp_ms=ts_ms,
                labels=tuple(sorted(labels.items())),
                source_path=member_name,
                line_no=_line_for(text, sample.name, receipt),
                scrape_time_ms=scrape_time_ms if scrape_time_ms is not None else None,
                capture_id=capture_id,
                capture_sha256=capture.sha256,
            ))


def load_capture(path: str, expected_sha256: Optional[str] = None) -> Capture:
    with open(path, "rb") as fh:
        raw = fh.read()
    sha = hashlib.sha256(raw).hexdigest()
    if expected_sha256 is not None and sha != expected_sha256:
        raise CaptureError(
            f"{path}: seal mismatch (expected {expected_sha256}, got {sha})")
    capture = Capture(path=path, sha256=sha)
    try:
        archive = tarfile.open(fileobj=io.BytesIO(raw), mode="r:*")
    except tarfile.TarError as exc:
        raise CaptureError(f"{path}: not a readable tar archive: {exc}") from exc
    member_meta: Dict[str, Dict] = {}
    with archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            capture.files.append(member.name)
            fh = archive.extractfile(member)
            if fh is None:
                continue
            text = fh.read().decode("utf-8", errors="replace")
            if member.name == "manifest.json":
                capture.manifest = json.loads(text)
                for entry in capture.manifest.get("members", []):
                    member_meta[entry["name"]] = entry
                continue
            if not member.name.endswith(".prom"):
                continue
            _parse_text(text, member.name, member_meta.get(member.name, {}), capture)
    capture.manifest.setdefault("capture_id", hashlib.sha256(raw).hexdigest()[:16])
    capture.manifest.setdefault("diagnostic_version", "v1")
    if not capture.observations:
        raise CaptureError(f"{path}: archive contained no metric samples")
    return capture
