"""File-backed control channel shared by the two processes.

Socket and even FIFO setup turned out to be awkward under this sandbox, while
regular files in the workspace are fully usable.  The channel is therefore a
tiny durable mailbox:

* the client writes ``<stream>.req`` atomically and appends its nonce to
  ``<stream>.reqlog``;
* the relay consumes the log strictly in order with its own cursor, and writes
  the reply for that nonce to ``<stream>.rep``;
* the client accepts only a reply whose nonce matches the request it sent, so
  a late reply from an earlier request can never be mistaken for this one.

Every message is passed through an atomically replaced file, so a reader never
observes a half-written request or reply.  This is scaffolding, not part of
the delivery protocol.
"""

import json
import os
import time

from .store import atomic_write, read_json, read_json_lines


class FileChannel:
    def __init__(self, control_dir, stream, poll=0.002, timeout=60.0):
        self.stream = stream
        self.dir = control_dir
        self.poll = poll
        self.timeout = timeout
        self.req = os.path.join(control_dir, f"{stream}.req")
        self.rep = os.path.join(control_dir, f"{stream}.rep")
        self.reqlog = os.path.join(control_dir, f"{stream}.reqlog")
        self.seq_path = os.path.join(control_dir, f"{stream}.seq")

    def _next_nonce(self):
        try:
            value = int(open(self.seq_path, encoding="utf-8").read().strip())
        except FileNotFoundError:
            value = 0
        value += 1
        atomic_write(self.seq_path, str(value))
        return value

    # -------------------------------------------------------------- client side
    def send(self, message):
        nonce = self._next_nonce()
        self._pending = nonce
        request = dict(message)
        request["nonce"] = nonce
        atomic_write(self.req, json.dumps(request, sort_keys=True))
        with open(self.reqlog, "ab") as f:
            f.write((str(nonce) + "\n").encode())

    def recv(self):
        expected = getattr(self, "_pending", None)
        deadline = time.monotonic() + self.timeout
        while True:
            if os.path.exists(self.rep):
                reply = read_json(self.rep)
                if reply.get("nonce") == expected:
                    os.unlink(self.rep)
                    return reply
                # A reply for some other request is not ours: remove it so the
                # relay can publish the real one.
                try:
                    os.unlink(self.rep)
                except FileNotFoundError:
                    pass
            if time.monotonic() > deadline:
                raise TimeoutError("relay did not reply")
            time.sleep(self.poll)

    # -------------------------------------------------------------- relay side
    def pending(self, after=-1):
        """Return the first logged request with a nonce greater than *after*.

        The log is append-only and the relay consumes it strictly in order,
        keeping its own cursor.  That avoids rereading a request just because
        an acknowledgement has not landed yet.
        """
        while True:
            log = read_json_lines(self.reqlog)
            for nonce in log:
                if nonce > after:
                    return self._read_request(nonce)
            time.sleep(self.poll)

    def _read_request(self, nonce):
        deadline = time.monotonic() + self.timeout
        while True:
            request = read_json(self.req)
            if request.get("nonce") == nonce:
                return request
            if time.monotonic() > deadline:
                raise TimeoutError("request file did not match the log")
            time.sleep(self.poll)

    def _read_request(self, nonce):
        request = read_json(self.req)
        deadline = time.monotonic() + self.timeout
        while request.get("nonce") != nonce:
            if time.monotonic() > deadline:
                raise TimeoutError("request file did not match the log")
            time.sleep(self.poll)
            request = read_json(self.req)
        return request

    def reply(self, message, nonce):
        reply = dict(message)
        reply["nonce"] = nonce
        atomic_write(self.rep, json.dumps(reply, sort_keys=True))
        deadline = time.monotonic() + self.timeout
        while os.path.exists(self.rep):
            if time.monotonic() > deadline:
                raise TimeoutError("client did not take the reply")
            time.sleep(self.poll)
        return reply


def prepare(control_dir, stream):
    """Reset a mailbox for a fresh scenario."""
    for suffix in (".req", ".rep", ".reqlog", ".seq"):
        path = os.path.join(control_dir, f"{stream}{suffix}")
        if os.path.exists(path):
            os.unlink(path)
