"""Buffered outbound pipeline with per-record journaling, differential
diagnosis, and per-record recovery."""

from .buffer import FrameSlot, RecordBuffer
from .diagnose import (
    BUFFER_CORRUPT,
    CLEAN,
    PACK_POLLUTION,
    SHORT_WRITE,
    Classification,
    RecoveryPlan,
    classify_failure,
    diagnose_buffer,
    reconcile,
    repack_stream,
    resolve_pending,
)
from .journal import AppendOnlyJournal
from .pump import Backlog, Pump, PumpChannel
from .receiver import Receiver
from .sender import BufferedSender, PackFailure

__all__ = [
    "AppendOnlyJournal",
    "Backlog",
    "BUFFER_CORRUPT",
    "BufferedSender",
    "CLEAN",
    "Classification",
    "FrameSlot",
    "PACK_POLLUTION",
    "PackFailure",
    "Pump",
    "PumpChannel",
    "Receiver",
    "RecordBuffer",
    "RecoveryPlan",
    "SHORT_WRITE",
    "classify_failure",
    "diagnose_buffer",
    "reconcile",
    "repack_stream",
    "resolve_pending",
]
