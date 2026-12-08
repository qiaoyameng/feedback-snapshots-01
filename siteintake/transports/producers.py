"""Shared producer specs and a channel outbox for outage/recovery replay."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


class ChannelUnavailable(RuntimeError):
    """Raised when a channel transport cannot be reached (cut/backlog)."""


@dataclass
class ChannelMessageSpec:
    """A message ready to be (re)sent through one channel binding."""

    channel: str
    event: Any
    transport_site: str | None = None
    extra_markers: dict[str, str] = field(default_factory=dict)
    label: str | None = None


class ReliableChannelSender:
    """Send specs; buffer anything that fails while the channel is cut.

    Buffered specs are re-encoded from their original CloudEvent on flush,
    so recovery replays the exact same evidence identity (same CE id),
    which the intake deduplicates.
    """

    def __init__(
        self, channel: str, sender: Callable[[ChannelMessageSpec], dict[str, Any]]
    ) -> None:
        self.channel = channel
        self._send = sender
        self.outbox: list[ChannelMessageSpec] = []
        self.delivered = 0
        self.buffered = 0

    def deliver(self, spec: ChannelMessageSpec) -> str:
        try:
            self._send(spec)
            self.delivered += 1
            return "delivered"
        except ChannelUnavailable:
            self.outbox.append(spec)
            self.buffered += 1
            return "buffered"

    def flush(self) -> dict[str, int]:
        sent = 0
        still_buffered: list[ChannelMessageSpec] = []
        for spec in self.outbox:
            try:
                self._send(spec)
                sent += 1
                self.delivered += 1
            except ChannelUnavailable:
                still_buffered.append(spec)
        self.outbox = still_buffered
        return {"flushed": sent, "remaining": len(still_buffered)}

    def pending_count(self) -> int:
        return len(self.outbox)
