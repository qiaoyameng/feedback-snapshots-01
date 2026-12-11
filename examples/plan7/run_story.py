#!/usr/bin/env python
"""Run the plan-7 monthly regional inbox story against real Huey storage.

From a checkout (or the installed package)::

    python examples/plan7/run_story.py

The scenario uses a durable SQLite Huey result store plus a sqlite
workflow ledger in a temporary directory, performs the cross-process
continuation handover, and prints a JSON verification report.  The exit
code is non-zero if any narrative invariant fails.
"""

import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__),
                                                '..', '..')))

from huey.contrib.plan7 import story_scenario  # noqa: E402


def main() -> int:
    report = story_scenario()
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    if not report['all_passed']:
        failed = [check['name'] for check in report['checks']
                  if not check['passed']]
        print('FAILED CHECKS: %s' % ', '.join(failed), file=sys.stderr)
        return 1
    print('\nAll %d plan-7 story checks passed.' % len(report['checks']),
          file=sys.stderr)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
