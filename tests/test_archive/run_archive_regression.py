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

"""Terminal entry point for the archive regression.

Examples
--------
Run every scenario under a disposable directory::

    python tests/test_archive/run_archive_regression.py

Keep the generated volumes for inspection::

    python tests/test_archive/run_archive_regression.py --root /tmp/archive-out

Skip the 200k-line memory scale run::

    python tests/test_archive/run_archive_regression.py --quick
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import scenarios  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="CloudEvent archive regression")
    parser.add_argument("--root", help="working directory (defaults to a temp dir)")
    parser.add_argument(
        "--quick", action="store_true", help="skip the 200k-line memory scenario"
    )
    args = parser.parse_args()

    root = Path(args.root) if args.root else Path(tempfile.mkdtemp(prefix="ce-archive-"))
    created_temp = args.root is None
    root.mkdir(parents=True, exist_ok=True)

    names = list(scenarios.SCENARIOS)
    if args.quick:
        names.remove("memory-scale")

    print(f"archive regression root: {root}")
    failures = 0
    for name in names:
        target = root / name
        target.mkdir(parents=True, exist_ok=True)
        try:
            detail = scenarios.SCENARIOS[name](target)
        except Exception:  # noqa: BLE001 - report any failure in the runner
            failures += 1
            print(f"FAIL {name}")
            traceback.print_exc()
            continue
        summary = f" {json.dumps(detail, sort_keys=True)}" if detail else ""
        print(f"PASS {name}{summary}")

    if created_temp:
        shutil.rmtree(root, ignore_errors=True)
    else:
        print(f"volumes preserved under {root}")

    print(f"{len(names) - failures}/{len(names)} scenarios passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
