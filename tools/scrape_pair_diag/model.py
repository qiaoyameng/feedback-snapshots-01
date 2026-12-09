"""Core data model for scrape replay diagnostics.

Every observation keeps the identity it had in the Prometheus exposition text:
the metric name, the ``station`` / ``receipt`` labels, the device timestamp
(the sample timestamp field, milliseconds) and the literal value text.
Nothing is synthesised: a missing timestamp or a missing reading stays missing.
"""

from dataclasses import dataclass
import math
from typing import Dict, Optional, Tuple

TEMPERATURE = "temperature"
RETURN_RATE = "return_rate"
SOURCES = (TEMPERATURE, RETURN_RATE)


@dataclass(frozen=True)
class Observation:
    source: str
    station: str
    receipt: str
    metric: str
    value: Optional[float]
    value_text: str
    timestamp_ms: Optional[int]
    labels: Tuple[Tuple[str, str], ...]
    source_path: str
    line_no: int
    # Metadata from the sealed capture manifest, never invented by the reader.
    scrape_time_ms: Optional[int] = None
    capture_id: str = ""
    capture_sha256: str = ""

    @property
    def timestamp_s(self) -> Optional[float]:
        if self.timestamp_ms is None:
            return None
        return self.timestamp_ms / 1000.0

    @property
    def scrape_time_s(self) -> Optional[float]:
        if self.scrape_time_ms is None:
            return None
        return self.scrape_time_ms / 1000.0

    @property
    def has_measurement_time(self) -> bool:
        return self.timestamp_ms is not None

    @property
    def has_reading(self) -> bool:
        return self.value is not None and not (
            math.isnan(self.value) or math.isinf(self.value))

    def label(self, name: str) -> Optional[str]:
        return dict(self.labels).get(name)

    def canonical_key(self) -> Tuple:
        return (self.station, self.source, self.receipt)

    def sort_key(self) -> Tuple:
        # Missing timestamps sort after real ones but are never matched.
        return (self.station, self.source,
                self.timestamp_ms if self.timestamp_ms is not None else 2**63,
                self.receipt)

    def logical(self) -> Dict:
        """Order-independent representation used for witness digests."""
        return {
            "source": self.source,
            "station": self.station,
            "receipt": self.receipt,
            "metric": self.metric,
            "value": _stable_float(self.value),
            "value_text": self.value_text,
            "timestamp_ms": self.timestamp_ms,
            "scrape_time_ms": self.scrape_time_ms,
            "labels": sorted(self.labels),
            "capture_id": self.capture_id,
        }

    def evidence_row(self) -> Dict:
        return {
            "station": self.station,
            "source": self.source,
            "receipt": self.receipt,
            "metric": self.metric,
            "value": _stable_float(self.value),
            "value_text": self.value_text,
            "measurement_time_s": self.timestamp_s,
            "scrape_time_s": self.scrape_time_s,
            "capture_id": self.capture_id,
            "capture_sha256": self.capture_sha256,
            "file": self.source_path,
            "line": self.line_no,
        }


def _stable_float(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    return value
