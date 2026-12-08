"""Append-only, signed event journal with idempotent delivery and acks.

Each journal record is a MessagePack envelope holding the raw event bytes
and an HMAC over exactly those bytes.  Records are hash chained; a sidecar
tail file holds the signed record count and the digest of the last record,
so a crash mid-append leaves detectable debris instead of a silently
shortened history.

Retries use the caller supplied ``event_id``: delivering an event id that is
already recorded never appends a second copy, while the full acknowledgment
history remains replayable.
"""

import hashlib
import hmac
import os

import msgpack

from .errors import JournalError

ZERO_DIGEST = b"\x00" * 32


class Journal:
    def __init__(self, path, signer):
        self.path = path
        self.signer = signer
        self.tail_path = f"{path}.tail"
        self._events = None
        self._by_id = None

    def _sign(self, payload):
        return hmac.new(self.signer.key, payload, hashlib.sha256).digest()

    def _write_tail(self, count, tail_digest):
        body = msgpack.packb(
            {"count": count, "tail": tail_digest},
            use_bin_type=True,
        )
        record = msgpack.packb(
            {"body": body, "key_id": self.signer.key_id, "sig": self._sign(body)},
            use_bin_type=True,
        )
        tmp = f"{self.tail_path}.tmp"
        with open(tmp, "wb") as stream:
            stream.write(record)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, self.tail_path)

    def append(self, event):
        """Append one event dict; it must carry a unique ``event_id``."""
        self.replay()
        event_id = event.get("event_id")
        if not isinstance(event_id, str) or not event_id:
            raise JournalError("event requires a non-empty event_id")
        if event_id in self._by_id:
            raise JournalError(f"event_id already recorded: {event_id!r}")
        inner = msgpack.packb(dict(event, seq=len(self._events)), use_bin_type=True)
        prev = self._tail_digest
        envelope = msgpack.packb(
            {"prev": prev, "event": inner, "sig": self._sign(inner)},
            use_bin_type=True,
        )
        record_digest = hashlib.sha256(envelope).digest()
        with open(self.path, "ab") as stream:
            stream.write(envelope)
            stream.flush()
            os.fsync(stream.fileno())
        stored_event = msgpack.unpackb(inner, raw=False)
        self._events.append(stored_event)
        self._by_id[event_id] = stored_event
        self._tail_digest = record_digest
        self._write_tail(len(self._events), record_digest)
        return stored_event

    def deliver(self, event_id, payload):
        """Idempotent delivery: return ``(event, already_delivered)``."""
        self.replay()
        existing = self._by_id.get(event_id)
        if existing is not None:
            return existing, True
        event = dict(payload)
        event["event_id"] = event_id
        event["type"] = event.get("type", "delivery")
        return self.append(event), False

    def acknowledge(self, event_id, consumer):
        """Record a signed acknowledgment for a delivered event."""
        self.replay()
        if event_id not in self._by_id:
            raise JournalError(f"cannot acknowledge unknown event: {event_id!r}")
        ack_id = f"ack:{event_id}:{consumer}:{len(self._events)}"
        return self.append(
            {
                "event_id": ack_id,
                "type": "ack",
                "target": event_id,
                "consumer": consumer,
            }
        )

    def ack_history(self, event_id):
        self.replay()
        return [
            event
            for event in self._events
            if event.get("type") == "ack" and event.get("target") == event_id
        ]

    def events(self):
        self.replay()
        return list(self._events)

    def replay(self, repair=False):
        """Verify signatures, the hash chain and the signed tail anchor."""
        events = []
        by_id = {}
        prev = ZERO_DIGEST
        tail_digest = ZERO_DIGEST
        valid_length = 0

        if os.path.exists(self.path):
            with open(self.path, "rb") as stream:
                data = stream.read()
            unpacker = msgpack.Unpacker(raw=False)
            unpacker.feed(data)
            while True:
                start = unpacker.tell()
                try:
                    envelope = unpacker.unpack()
                except msgpack.OutOfData:
                    break
                except Exception as exc:
                    if not repair:
                        raise JournalError("truncated or malformed journal record") from exc
                    break
                end = unpacker.tell()
                raw_envelope = bytes(data[start:end])
                try:
                    inner = envelope["event"]
                    signature = envelope["sig"]
                    env_prev = envelope["prev"]
                except (KeyError, TypeError) as exc:
                    raise JournalError("journal envelope is missing fields") from exc
                if not hmac.compare_digest(signature, self._sign(inner)):
                    raise JournalError("journal event signature verification failed")
                if not hmac.compare_digest(env_prev, prev):
                    raise JournalError("journal hash chain is broken")
                event = msgpack.unpackb(inner, raw=False)
                if event.get("seq") != len(events):
                    raise JournalError("journal sequence number mismatch")
                event_id = event.get("event_id")
                if event_id in by_id:
                    raise JournalError(f"duplicate event_id in journal: {event_id!r}")
                tail_digest = hashlib.sha256(raw_envelope).digest()
                prev = tail_digest
                by_id[event_id] = event
                events.append(event)
                valid_length = end

        if repair and os.path.exists(self.path) and os.path.getsize(self.path) != valid_length:
            with open(self.path, "r+b") as stream:
                stream.truncate(valid_length)
                stream.flush()
                os.fsync(stream.fileno())
        if repair:
            self._write_tail(len(events), tail_digest)
        else:
            self._assert_tail(len(events), tail_digest)

        self._events = events
        self._by_id = by_id
        self._tail_digest = tail_digest
        return list(events)

    def _assert_tail(self, count, tail_digest):
        if not os.path.exists(self.tail_path):
            if count == 0 and not os.path.exists(self.path):
                return
            raise JournalError("journal tail anchor is missing")
        try:
            with open(self.tail_path, "rb") as stream:
                tail_record = msgpack.unpackb(stream.read(), raw=False)
            body = tail_record["body"]
            tail = msgpack.unpackb(body, raw=False)
        except (KeyError, TypeError, ValueError, msgpack.UnpackValueError, msgpack.FormatError) as exc:
            raise JournalError("journal tail anchor is unreadable or corrupt") from exc
        key = self.signer.key
        if tail_record.get("key_id") != self.signer.key_id or not hmac.compare_digest(
            tail_record.get("sig", b""),
            hmac.new(key, body, hashlib.sha256).digest(),
        ):
            raise JournalError("journal tail anchor signature failed")
        if tail["count"] != count or not hmac.compare_digest(tail["tail"], tail_digest):
            raise JournalError("journal tail anchor does not match the record chain")
