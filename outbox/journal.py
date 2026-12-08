"""Append-only JSONL journal: the persistent record each end keeps."""

import json
import os


class AppendOnlyJournal:
    def __init__(self, path):
        self.path = str(path)
        self._fh = open(self.path, "ab", buffering=0)

    def append(self, **event):
        self._fh.write(json.dumps(event, sort_keys=True).encode("utf-8") + b"\n")

    def sync(self):
        os.fsync(self._fh.fileno())

    def close(self):
        self._fh.close()

    def read_all(self):
        events = []
        try:
            with open(self.path, "rb") as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        events.append(json.loads(line))
        except FileNotFoundError:
            pass
        return events
