"""Process-wide archive byte meter.

Every archive read in this tool goes through :func:`count` so the handover can
state, with evidence, how many stored bytes a determination run touched.
Decompressed bytes are *not* counted as archive bytes; the unit is bytes read
from the filesystem, which is what cold-storage billing and re-review cost use.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field


@dataclass
class Meter:
    total: int = 0
    by_source: dict[str, int] = field(default_factory=dict)

    def count(self, source: str, nbytes: int) -> None:
        if nbytes <= 0:
            return
        self.total += nbytes
        self.by_source[source] = self.by_source.get(source, 0) + nbytes

    def snapshot(self) -> dict[str, int]:
        return {"total": self.total, **{f"bytes_{k}": v for k, v in sorted(self.by_source.items())}}

    def reset(self) -> None:
        self.total = 0
        self.by_source.clear()


METER = Meter()


def count(source: str, nbytes: int) -> None:
    METER.count(source, nbytes)


@contextmanager
def scope():
    """Reset the meter around one determination for clean accounting."""

    METER.reset()
    try:
        yield METER
    finally:
        pass
