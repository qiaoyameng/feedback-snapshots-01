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

"""Stream a large volume in a fresh process and report peak memory.

The driver never retains a record: each framed blob is generated, pumped and
released.  Peak Python heap (``tracemalloc``) and peak resident set size
(``ru_maxrss``) are printed as JSON so the pytest layer can compare the 20k and
200k runs under an identical body/chunk distribution.
"""

from __future__ import annotations

import argparse
import gc
import json
import resource
import sys
import tracemalloc
from pathlib import Path

from _helpers import near_limit_wire, stream_template_blobs
from journal import Journal


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("root")
    parser.add_argument("count", type=int)
    parser.add_argument("--segment-limit", type=int, default=10000)
    args = parser.parse_args()

    journal = Journal(Path(args.root), segment_record_limit=args.segment_limit)
    gc.collect()
    tracemalloc.start()

    written = 0
    large = 0
    for blob in stream_template_blobs(args.count):
        written += journal.ingest([blob])
        if written % 5000 == 0:
            # Legal large objects stay accepted at scale and never bypass cap.
            spec = near_limit_wire(1_000_000 + written)
            written += journal.ingest([spec.framed])
            large += 1

    journal.close()
    _, peak_py = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    maxrss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        # macOS reports bytes; normalize to kilobytes like Linux.
        maxrss_kb //= 1024

    # Independent streaming readback: count without holding events.
    reader = Journal(Path(args.root), read_only=True)
    readback = sum(1 for _ in reader.read_all())

    print(
        json.dumps(
            {
                "count": args.count,
                "written": written,
                "large": large,
                "readback": readback,
                "peak_py_kb": peak_py // 1024,
                "maxrss_kb": maxrss_kb,
                "segments": len(reader.sealed_segments()),
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
