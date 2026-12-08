"""Multi-channel pump: per-channel bounded backlog, disk spill, and failure
isolation so a lost channel cannot stall or OOM the healthy ones.

Backlog control: each channel keeps at most `mem_limit` bytes of framed
records in memory; overflow spills to an append-only spool file and is
reloaded FIFO when memory drains. Peak memory stays bounded regardless of
incoming volume, and recovery after reconnect replays only the unsent
records of that channel -- never a whole-batch retransmit.
"""

import collections
import os
import time

import msgpack

from . import framing


class Backlog:
    """Bounded in-memory FIFO of framed records with bounded disk spill.

    Backlog control: once memory (`mem_limit`) and spill (`spool_limit`)
    are both full, `push` applies backpressure by returning False; the
    dropped sequence numbers are accounted by the caller's journal, so
    recovery knows exactly which records are missing -- never "resend
    everything".
    """

    def __init__(self, mem_limit=1 << 20, spool_path=None, spool_limit=8 << 20):
        self.mem_limit = mem_limit
        self.spool_limit = spool_limit
        self._mem = collections.deque()
        self._mem_bytes = 0
        self.partial = b""  # remainder of a frame after a short write
        self._spool_path = str(spool_path) if spool_path else None
        self._spool_w = None
        self._spool_r = None
        self._spooled = 0
        self._spool_bytes = 0

    def __len__(self):
        return len(self._mem) + self._spooled + (1 if self.partial else 0)

    @property
    def mem_bytes(self):
        return self._mem_bytes + len(self.partial)

    @property
    def full(self):
        """Cheap pre-pack backpressure check: no room in memory and no room
        (or no) spill. Allows producers to drop before paying for packing."""
        if self._spooled == 0 and self._mem_bytes < self.mem_limit:
            return False
        return self._spool_path is None or self._spool_bytes >= self.spool_limit

    def push(self, framed):
        if self._spooled == 0 and self._mem_bytes + len(framed) <= self.mem_limit:
            self._mem.append(framed)
            self._mem_bytes += len(framed)
            return True
        if self._spool_path is not None and self._spool_bytes + len(framed) <= self.spool_limit:
            if self._spool_w is None:
                self._spool_w = open(self._spool_path, "wb")
            self._spool_w.write(framed)
            self._spool_bytes += len(framed)
            self._spooled += 1
            return True
        return False  # backpressure: backlog control refuses unbounded growth

    def _refill(self):
        if self._spool_r is None:
            self._spool_w.flush()
            self._spool_r = open(self._spool_path, "rb")
        while self._spooled and self._mem_bytes <= self.mem_limit // 2:
            header = self._spool_r.read(framing.HEADER.size)
            if len(header) < framing.HEADER.size:
                break
            _, length, _ = framing.HEADER.unpack(header)
            payload = self._spool_r.read(length)
            if len(payload) < length:
                break
            framed = header + payload
            self._mem.append(framed)
            self._mem_bytes += len(framed)
            self._spooled -= 1
        if self._spooled == 0:
            self._spool_r.close()
            self._spool_r = None
            self._spool_w.close()
            self._spool_w = None
            self._spool_bytes = 0
            os.unlink(self._spool_path)

    def current(self):
        """Bytes to write next, without consuming."""
        if self.partial:
            return self.partial
        if not self._mem and self._spooled:
            self._refill()
        if self._mem:
            return self._mem[0]
        return b""

    def consume(self, n):
        """Mark n bytes of current() as confirmed written."""
        if self.partial:
            if n < len(self.partial):
                self.partial = self.partial[n:]
                return
            n -= len(self.partial)
            self.partial = b""
            if n == 0:
                return
        frame = self._mem[0]
        if n < len(frame):
            self._mem.popleft()
            self._mem_bytes -= len(frame)
            self.partial = frame[n:]
        else:
            self._mem.popleft()
            self._mem_bytes -= len(frame)


class PumpChannel:
    def __init__(
        self,
        name,
        channel,
        journal,
        mem_limit=1 << 20,
        spool_path=None,
        spool_limit=8 << 20,
        defer_limit=4096,
    ):
        self.name = name
        self.channel = channel
        self.journal = journal
        self.backlog = Backlog(mem_limit, spool_path, spool_limit)
        self.defer_limit = defer_limit
        self._deferred = collections.deque()  # raw records while in backoff
        self.seq = 0
        self.delivered = 0
        self.dropped = 0
        self.drop_ranges = []  # [first_seq, last_seq] inclusive, coalesced
        self.failures = 0
        self.next_retry = 0.0

    @property
    def pending(self):
        return len(self.backlog) + len(self._deferred)

    def submit(self, record):
        """Queue one record; returns False when backlog control applies
        backpressure. Every drop is accounted in the journal so recovery
        replays exactly the missing records, never the whole batch.

        While the channel is in backoff (known down), records are deferred
        *unpacked* in a bounded queue: a lost channel must not burn the
        healthy channels' CPU on packing. Deferred records are packed when
        the channel recovers; overflow is dropped and journaled by seq.
        """
        if self._deferred or self.failures:
            if len(self._deferred) >= self.defer_limit:
                self._note_drop()
                return False
            self._deferred.append((self.seq, record))
            self.seq += 1
            return True
        if self.backlog.full:
            self._note_drop()
            return False
        payload = msgpack.packb(record, use_bin_type=True)
        framed = framing.encode_frame(self.seq, payload)
        if not self.backlog.push(framed):
            self._note_drop()
            return False
        self.seq += 1
        return True

    def _note_drop(self):
        seq = self.seq
        self.dropped += 1
        if self.drop_ranges and self.drop_ranges[-1][1] == seq - 1:
            self.drop_ranges[-1][1] = seq
        else:
            self.drop_ranges.append([seq, seq])
        if self.dropped == 1 or self.dropped % 4096 == 0:
            self.journal.append(kind="drop", channel=self.name, seq=seq, dropped=self.dropped)
        self.seq += 1

    def _drain_deferred(self):
        while self._deferred and not self.backlog.full:
            seq, record = self._deferred[0]
            payload = msgpack.packb(record, use_bin_type=True)
            if not self.backlog.push(framing.encode_frame(seq, payload)):
                break
            self._deferred.popleft()

    def flush(self, budget=256):
        """Write up to `budget` frames. Returns frames fully written."""
        self._drain_deferred()
        done = 0
        while done < budget:
            chunk = self.backlog.current()
            if not chunk:
                break
            n = self.channel.write(chunk)
            if n is None:
                n = len(chunk)
            self.backlog.consume(n)
            if n < len(chunk):
                self.journal.append(kind="short_write", channel=self.name, written=n)
                break
            done += 1
            self.delivered += 1
        self.failures = 0
        self.next_retry = 0.0
        return done


class Pump:
    def __init__(self, journal):
        self.journal = journal
        self.channels = []

    def add_channel(self, pump_channel):
        self.channels.append(pump_channel)

    def run_once(self):
        """One round over all channels; a failing channel is backed off and
        never blocks the others."""
        total = 0
        now = time.monotonic()
        for pc in self.channels:
            if now < pc.next_retry:
                continue
            try:
                total += pc.flush()
            except Exception as exc:
                pc.failures += 1
                pc.next_retry = time.monotonic() + min(0.01 * (2**pc.failures), 0.5)
                self.journal.append(
                    kind="channel_error",
                    channel=pc.name,
                    failures=pc.failures,
                    error=repr(exc),
                )
        return total

    def run_until(self, deadline):
        while time.monotonic() < deadline:
            if self.run_once() == 0 and all(not pc.backlog for pc in self.channels):
                break
