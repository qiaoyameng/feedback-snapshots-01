#  Copyright 2026-Present The CloudEvents Authors
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""Fresh-process driver that simulates a kill between save and confirm-close.

Modes
-----
``write``   stage every batch frame (each is flushed + fsynced), append a
            dangling JSON object without its trailing LF, then hard-exit
            *before* the volume is renamed to ``.closed``.
``retry``   reopen the journal (the stale ``.open`` volume is quarantined),
            re-pump the same batch through the chunked ingress and commit.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from _helpers import crash_batch, lcg_chunks
from journal import Journal


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("write", "retry"))
    parser.add_argument("root")
    parser.add_argument("--segment-limit", type=int, default=5)
    args = parser.parse_args()

    root = Path(args.root)
    specs = crash_batch()

    if args.mode == "write":
        journal = Journal(root, segment_record_limit=args.segment_limit)
        for spec in specs:
            journal.stage_frame(spec.wire)
        # A syntactically closed JSON object with no trailing delimiter: this
        # must never become an acknowledged record.
        dangling = specs[0].wire
        journal._active.write(dangling)  # noqa: SLF001 - crash simulation
        journal._active.flush()
        os.fsync(journal._active.fileno())
        # Hard stop: no close(), so the .open -> .closed rename never happens.
        os._exit(0)

    journal = Journal(root, segment_record_limit=args.segment_limit)

    def chunk_stream():
        for spec in specs:
            yield from lcg_chunks(spec.framed, seed=spec.index + 1)

    acknowledged = journal.ingest(chunk_stream())
    journal.close()
    print(f"acknowledged={acknowledged}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
