"""End-to-end demo of the night-shift scenario.

Run with::

    python -m nightshift.demo --out /tmp/nightshift-demo

The demo uses a real Huey consumer (two threads) against a shared SQLite
ledger and reproduces:

1. the scheduled run publishing the old East edition and the unchanged West
   output;
2. the manual re-run receiving a new East comparison table while the West
   subjob is reused;
3. a blocked attempt whose new East artifact is unreadable, which leaves the
   previously published report and the West output untouched;
4. a restart, after which the audit explains which trigger published and
   which reused the same publication.

All JSON artifacts are written under ``--out`` so the result can be inspected
after the process exits.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from huey import SqliteHuey

from nightshift.model import EditionSlot
from nightshift.model import EditionUnreadable
from nightshift.service import NightshiftService
from nightshift.store import NightshiftStore
from nightshift.tasks import register_tasks


DAY = '2026-12-12'


def _write(path, payload):
    with open(path, 'w', encoding='utf8') as fh:
        json.dump(payload, fh, indent=2, sort_keys=True, ensure_ascii=False)
        fh.write('\n')


def run_demo(out_dir):
    os.makedirs(out_dir, exist_ok=True)
    ledger_path = os.path.join(out_dir, 'nightshift.sqlite')
    huey_path = os.path.join(out_dir, 'huey.db')
    if os.path.exists(ledger_path):
        os.unlink(ledger_path)
    for suffix in ('', '-wal', '-shm'):
        candidate = huey_path + suffix
        if os.path.exists(candidate):
            os.unlink(candidate)

    store = NightshiftStore(ledger_path)
    service = NightshiftService(store)
    huey = SqliteHuey('nightshift-demo', filename=huey_path)

    east_old = [{'line': 1, 'quantity': 3, 'code': 'E-OLD-1'}]
    east_new = [{'line': 1, 'quantity': 4, 'code': 'E-NEW-1'},
                {'line': 2, 'quantity': 2, 'code': 'E-NEW-2'}]
    west = [{'line': 1, 'quantity': 5, 'code': 'W-1'}]

    service.register_edition('E-OLD', DAY, 'east', 'east-old-input', east_old)
    service.register_edition('W-1', DAY, 'west', 'west-input', west)
    service.define_parent(
        'P-OLD', DAY, 'night-shift-v1',
        [EditionSlot('east', 'E-OLD', 'east-old-input'),
         EditionSlot('west', 'W-1', 'west-input')],
        note='scheduled path, old East comparison table')

    # The manual re-run arrives with a new East table.  West is unchanged.
    service.register_edition('E-NEW', DAY, 'east', 'east-new-input', east_new)
    service.define_parent(
        'P-NEW', DAY, 'night-shift-v2',
        [EditionSlot('east', 'E-NEW', 'east-new-input'),
         EditionSlot('west', 'W-1', 'west-input')],
        note='manual re-run, new East comparison table')

    # A third edition whose artifact cannot be read yet.
    store.define_edition('E-UNREADABLE', DAY, 'east', 'east-unreadable-input',
                         None, complete=False)
    service.define_parent(
        'P-UNREADABLE', DAY, 'night-shift-v3',
        [EditionSlot('east', 'E-UNREADABLE', 'east-unreadable-input'),
         EditionSlot('west', 'W-1', 'west-input')],
        note='new East artifact not yet readable')

    def unreadable_reader(edition):
        raise EditionUnreadable(
            'artifact for %s is not readable yet' % edition.edition_id)

    tasks = register_tasks(huey, service)

    consumer = huey.create_consumer(workers=2, check_worker_health=False)
    consumer.start()
    outputs = {}
    try:
        # Round 1: the scheduled path publishes the old table.
        r1 = tasks.scheduled_night_table(DAY, 'P-OLD')
        outputs['scheduled_v1'] = r1.get(blocking=True, timeout=20)

        # Round 2: both triggers run the new edition.  The scheduled path
        # fetches the new East table and reuses the unaffected West subjob;
        # the manual path then reuses the whole accurate result and gets a
        # receipt for the same publication.
        r2 = tasks.scheduled_night_table(DAY, 'P-NEW')
        outputs['scheduled_v2'] = r2.get(blocking=True, timeout=20)
        r3 = tasks.manual_night_table(DAY, 'P-NEW')
        outputs['manual_v2'] = r3.get(blocking=True, timeout=20)

        # Round 3: an unreadable East artifact blocks only that attempt.
        service.set_reader('east', unreadable_reader)
        r4 = tasks.manual_night_table(DAY, 'P-UNREADABLE')
        outputs['blocked_unreadable'] = r4.get(blocking=True, timeout=20)
        service.set_reader('east', None)
    finally:
        consumer.stop(graceful=True)
        huey.storage.close()

    _write(os.path.join(out_dir, '01-scheduled-v1.json'),
           outputs['scheduled_v1'])
    _write(os.path.join(out_dir, '02-scheduled-v2.json'),
           outputs['scheduled_v2'])
    _write(os.path.join(out_dir, '03-manual-v2.json'), outputs['manual_v2'])
    _write(os.path.join(out_dir, '04-blocked-unreadable.json'),
           outputs['blocked_unreadable'])

    # Close the ledger and re-open from disk: the audit must come from durable
    # state only.
    store.close()
    reopened = NightshiftStore(ledger_path)
    try:
        audit_service = NightshiftService(reopened)
        # Same-day v2: v1's publisher and v2's reuser are explained separately.
        v2_audit = audit_service.rerun_receipt(DAY, 'P-NEW')
        v1_audit = audit_service.rerun_receipt(DAY, 'P-OLD')
        current = audit_service.current_receipt(DAY)
        reports = audit_service.old_reports(DAY)
        events = reopened.events(DAY)
    finally:
        reopened.close()

    _write(os.path.join(out_dir, '05-audit-v1.json'), v1_audit)
    _write(os.path.join(out_dir, '06-audit-v2.json'), v2_audit)
    _write(os.path.join(out_dir, '07-current.json'), current)
    _write(os.path.join(out_dir, '08-reports.json'), reports)
    _write(os.path.join(out_dir, '09-events.json'), events)
    return outputs, v1_audit, v2_audit


def _summary(v1_audit, v2_audit):
    lines = []
    for label, audit in (('v1', v1_audit), ('v2', v2_audit)):
        if audit is None:
            continue
        lines.append('%s published by %s (%s)' % (
            audit['publication']['publication_id'],
            audit['published_by_trigger'],
            audit['published_by_run']))
        for item in audit['triggers']:
            if item['published_by_this_run']:
                verb = 'published'
            elif item['reused_same_publication']:
                verb = 'reused the same publication'
            else:
                verb = item['publish_kind']
            areas = ', '.join('%s%s' % (
                sub['area'], '(reused)' if sub['reused'] else '(fetched)')
                for sub in item['subjobs'])
            lines.append('  %s %s -> %s; subjobs: %s' % (
                label, item['trigger'], verb, areas))
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Night-shift publish-once demo.')
    parser.add_argument('--out', default='nightshift-demo',
                        help='directory for JSON artifacts')
    args = parser.parse_args(argv)
    outputs, v1_audit, v2_audit = run_demo(args.out)
    print(_summary(v1_audit, v2_audit))
    print('artifacts written to %s' % os.path.abspath(args.out))
    return 0


if __name__ == '__main__':
    sys.exit(main())
