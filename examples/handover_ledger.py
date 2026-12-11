#!/usr/bin/env python
"""Reproduce the corrupted two-route handover stream.

Run from the repository root::

    python examples/handover_ledger.py

The scenario, in order:

1. New route delivers 甲 v3.
2. A crash happens before the old route's later signature is recorded.
3. The month-end manifest covers 甲 through v3 only.
4. The old route replays 甲 v3 with the same signature, then delivers
   甲 v2 (covered) and 乙 v4 (the manifest never mentions 乙).
5. A later manifest explicitly retracts 乙 v4.

The printed account shows two real route deliveries for 甲 v3, a single
business settlement, and 乙 v4 reaching the receiver normally.
"""

from __future__ import annotations

import json
import os
import tempfile

from kombu.handover import CoverageManifest, HandoverLedger, HandoverReceiver


def main() -> None:
    workdir = tempfile.mkdtemp(prefix='kombu-handover-')
    path = os.path.join(workdir, 'handover.sqlite')

    with HandoverLedger(path) as ledger:
        receiver = HandoverReceiver(ledger)

        # 1. the new route delivers 甲 v3 and the business receiver takes it
        receiver.receive_from_new('new-3', '甲', 3, {'amount': 30})
        print('new route registered new-3; crash before old-3 is recorded')

    # 2. restart: only the new route's signature is on disk
    with HandoverLedger(path) as ledger:
        receiver = HandoverReceiver(ledger)
        print('after restart, new-3 known:', ledger.delivery('new', 'new-3')
              is not None)
        print('after restart, old-3 known:', ledger.delivery('old', 'old-3')
              is not None)

        # 3. the month-end manifest covers 甲 through v3, and says nothing
        #    about 乙
        ledger.apply_manifest(CoverageManifest(
            manifest_id='month-end', revision=1, covered={'甲': 3}))

        # 4. the old route resumes with the same signature, then sends the
        #    covered v2 and the uncovered 乙 v4
        replayed = receiver.receive_from_old('old-3', '甲', 3,
                                             {'amount': 30})
        covered = receiver.receive_from_old('old-2', '甲', 2)
        uncovered = receiver.receive_from_old('old-4', '乙', 4,
                                              {'amount': 40})

        print(f'old-3 replay -> {replayed.outcome.value}, replayed='
              f'{replayed.replayed}')
        print(f'甲 v2 -> {covered.outcome.value}')
        print(f'乙 v4 -> {uncovered.outcome.value}')

        # 5. a later manifest explicitly retracts 乙 v4; this is the only
        #    thing that removes it from the current result
        receiver.ack('old', 'old-4')
        print('ACK alone keeps 乙 v4:',
              ledger.selection('乙') is not None)
        ledger.apply_manifest(CoverageManifest(
            manifest_id='month-end-fix', revision=2,
            covered={'甲': 3}, retracted={'乙': (4,)}))
        print('explicit retraction removes 乙 v4:',
              ledger.selection('乙') is None)

        statement = ledger.statement()

    print()
    print(json.dumps({
        'route_deliveries': statement['route_deliveries'],
        'business_settlements': statement['business_settlements'],
        'current_result': statement['current_result'],
        'checkpoints': statement['checkpoints'],
        'intake': statement['intake'],
    }, ensure_ascii=False, indent=2))
    print()
    print('ledger kept at', path)


if __name__ == '__main__':
    main()
