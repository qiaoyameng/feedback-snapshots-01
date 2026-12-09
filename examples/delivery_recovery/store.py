"""Durable files, atomic replacement, and an append-only evidence log.

The contract treats every file as evidence: it is written to a temporary
sibling, fsynced, renamed atomically, and only then acknowledged.  There is no
window in which a crash can expose a half-written state file under its final
name.
"""

import json
import os
import tempfile


class EvidenceError(RuntimeError):
    pass


def fsync_dir(path):
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path, data, mode=None):
    if isinstance(data, str):
        data = data.encode("utf-8")
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
        fsync_dir(directory)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


atomic_write_bytes = atomic_write


def write_json(path, value):
    atomic_write(path, json.dumps(value, sort_keys=True, indent=2) + "\n")


def read_json(path, default=None):
    try:
        with open(path, "rb") as f:
            return json.loads(f.read().decode("utf-8"))
    except FileNotFoundError:
        if default is not None:
            return default
        raise


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def append_line_sync(path, line):
    """Append one JSON line and fsync before returning.

    Used for journals that must survive a crash between two atomic state
    files.  Readers tolerate a torn final line by discarding it.
    """
    data = (json.dumps(line, sort_keys=True) + "\n").encode("utf-8")
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    with open(path, "ab") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def read_json_lines(path):
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return []
    out = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line.decode("utf-8")))
        except ValueError:
            break  # torn tail; ignore it
    return out


def jsonl_digest(path):
    """Digest of every complete journal line, independent of the last torn line."""
    import hashlib

    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return h.hexdigest()
    complete_end = raw.rfind(b"\n")
    if complete_end < 0:
        return h.hexdigest()
    h.update(raw[: complete_end + 1])
    return h.hexdigest()


def append_file_sync(path, data):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    with open(path, "ab") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    fsync_dir(directory)
