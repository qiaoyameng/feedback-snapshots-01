"""Build two generations of shift archives with real Kombu publication.

The sample models a shift-rule migration:

* The legacy archive job reads the shift from the signed report body.
* The current archive job reads the shift from a signed transport header.

Both generations are produced by publishing with :class:`kombu.Producer` and
consuming with :class:`kombu.Queue`, using the in-memory transport.  The
in-memory transport still uses the normal virtual-transport message
preparation, routing, header and ``delivery_info`` handling, so the sample
exercises the same publication path as a broker-backed virtual transport.

Run it from the repository root::

    python examples/archive_generations.py --output /tmp/shift-archives

The command writes ``generation-1.json``, ``generation-2.json``,
``ledger.json``, ``current-stats.json``, ``rejected.json`` and
``binding-history.json`` under the output directory, then prints a summary.

The scenario covers:

* an original batch published during the transition whose body and header are
  both ``morning``;
* the same original re-published after the binding switch with an ``evening``
  header, while the already materialised legacy archive keeps body ``morning``,
  rule ``shift-rules-v1``, its source receipt and its legacy binding;
* an ``evening`` header that is accepted for current statistics only when it
  carries the current schema, rule version and signature, and its receipt has
  not already been counted;
* a new message that stays queued during the switch and is absent from the
  old archive until the current route actually consumes it;
* one original delivered through both routes with opposite, individually
  valid shifts, interrupted between the two receipts: recovery keeps one work
  record and both consumption sources.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import uuid
from dataclasses import dataclass
from pathlib import Path

from kombu import Connection, Exchange, Producer, Queue

MORNING = 'morning'
EVENING = 'evening'

LEGACY_RULE = 'shift-rules-v1'
CURRENT_RULE = 'shift-rules-v2'
LEGACY_SCHEMA = 'legacy-report-body-v1'
CURRENT_SCHEMA = 'shift-header-v2'


class ArchiveError(Exception):
    """Base error for a report that cannot enter an archive."""


class InvalidCurrentReport(ArchiveError):
    """A current-route report without a valid current header."""


@dataclass(frozen=True)
class ShiftRule:
    """A versioned rule describing where the effective shift comes from."""

    version: str
    shift_source: str
    schema: str
    description: str

    def as_dict(self):
        return {
            'version': self.version,
            'shift_source': self.shift_source,
            'schema': self.schema,
            'description': self.description,
        }


RULES = {
    LEGACY_RULE: ShiftRule(
        LEGACY_RULE,
        'body',
        LEGACY_SCHEMA,
        'Legacy archive job: use the signed shift field in the report body.',
    ),
    CURRENT_RULE: ShiftRule(
        CURRENT_RULE,
        'header',
        CURRENT_SCHEMA,
        'Current archive job: use the signed shift transport header.',
    ),
}


def _signed_fields(document):
    return {key: value for key, value in document.items() if key != 'signature'}


def _digest(document):
    payload = json.dumps(
        _signed_fields(document),
        sort_keys=True,
        separators=(',', ':'),
        ensure_ascii=False,
    ).encode('utf-8')
    return hashlib.sha256(payload).hexdigest()


def sign(document):
    """Return a copy of *document* with its signature attached."""
    signed = dict(document)
    signed['signature'] = _digest(signed)
    return signed


def verify_signature(document):
    """Return whether a signed document still matches its signature."""
    signature = document.get('signature')
    if not signature:
        return False
    return hmac.compare_digest(signature, _digest(document))


def make_report(report_id, shift=MORNING, rule_version=LEGACY_RULE,
                receipt=None, **extra):
    """Create the signed source report for a daily production line."""
    return sign({
        'report_id': report_id,
        'shift': shift,
        'rule_version': rule_version,
        'receipt': receipt or f'rcpt-{report_id}',
        **extra,
    })


def make_header(report, shift, rule_version, schema):
    """Create the signed transport header for a current-route delivery."""
    return sign({
        'report_id': report['report_id'],
        'receipt': report['receipt'],
        'shift': shift,
        'rule_version': rule_version,
        'report_schema': schema,
    })


def read_legacy_message(message):
    """Archive one legacy delivery by reading the signed report body."""
    body = message.payload
    if not isinstance(body, dict):
        raise ArchiveError('legacy report body must be a mapping')
    rule_version = body.get('rule_version')
    if rule_version != LEGACY_RULE:
        raise ArchiveError(f'unsupported legacy rule version {rule_version!r}')
    if not verify_signature(body):
        raise ArchiveError('legacy report signature does not match')

    rule = RULES[rule_version]
    headers = dict(message.headers or {})
    return {
        'generation': 1,
        'route': 'legacy',
        'report_id': body['report_id'],
        'shift': body['shift'],
        'shift_source': 'body',
        'rule_version': rule_version,
        'rule': rule.as_dict(),
        'receipt': body['receipt'],
        # Evidence of what this delivery actually carried, so a later
        # publication cannot silently rewrite it.
        'header_shift': headers.get('shift'),
        'header_rule_version': headers.get('rule_version'),
        'binding': dict(message.delivery_info),
        'delivery_tag': message.delivery_tag,
    }


def read_current_message(message):
    """Archive one current delivery by reading the signed transport header.

    The body is deliberately not used to choose the shift.  A body carrying
    the same, or the opposite, value cannot change the source of the result.
    """
    headers = dict(message.headers or {})
    if headers.get('report_schema') != CURRENT_SCHEMA:
        raise InvalidCurrentReport(
            f"current report schema must be {CURRENT_SCHEMA!r}",
        )
    rule_version = headers.get('rule_version')
    if rule_version != CURRENT_RULE:
        raise InvalidCurrentReport(
            f'unsupported current rule version {rule_version!r}',
        )
    if not verify_signature(headers):
        raise InvalidCurrentReport('current report header signature does not match')

    body = message.payload
    if not isinstance(body, dict):
        raise InvalidCurrentReport('current report body must be a mapping')

    rule = RULES[rule_version]
    return {
        'generation': 2,
        'route': 'current',
        'report_id': headers['report_id'],
        'shift': headers['shift'],
        'shift_source': 'header',
        'rule_version': rule_version,
        'rule': rule.as_dict(),
        'receipt': headers['receipt'],
        'header_schema': headers['report_schema'],
        'body_shift': body.get('shift'),
        'binding': dict(message.delivery_info),
        'delivery_tag': message.delivery_tag,
    }


@dataclass(frozen=True)
class Route:
    """One archive route and the rule its consumer applies."""

    name: str
    generation: int
    exchange: Exchange
    queue: Queue
    rule_version: str
    schema: str
    shift_source: str


class ArchiveWorld:
    """A broker, two archive routes, and their persisted outputs."""

    def __init__(self, output_dir, prefix='shift-archive'):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.prefix = prefix

        self.connection = Connection('memory://')
        self.channel = self.connection.channel()
        exchange = Exchange(f'{prefix}.reports', type='direct', durable=False)
        self.legacy = Route(
            name='legacy',
            generation=1,
            exchange=exchange,
            queue=Queue(
                f'{prefix}.archive.legacy',
                exchange=exchange,
                routing_key=f'{prefix}.reports.legacy',
                durable=False,
            ),
            rule_version=LEGACY_RULE,
            schema=LEGACY_SCHEMA,
            shift_source='body',
        )
        self.current = Route(
            name='current',
            generation=2,
            exchange=exchange,
            queue=Queue(
                f'{prefix}.archive.current',
                exchange=exchange,
                routing_key=f'{prefix}.reports.current',
                durable=False,
            ),
            rule_version=CURRENT_RULE,
            schema=CURRENT_SCHEMA,
            shift_source='header',
        )
        self.legacy.queue(self.channel).declare()
        self.current.queue(self.channel).declare()

        self.producer = Producer(self.channel, serializer='json')
        self.archives = {1: [], 2: []}
        self.rejected = []
        self.ledger = {}
        self.stats = {
            'counts': {MORNING: 0, EVENING: 0},
            'receipts': {},
            'duplicates': [],
            'entries': [],
        }
        self.binding_history = []
        self.interruptions = []

    def close(self):
        self.connection.close()

    def publish_legacy(self, report, headers, declare=True):
        return self._publish(self.legacy, report, headers, declare=declare)

    def publish_current(self, report, headers, declare=True):
        return self._publish(self.current, report, headers, declare=declare)

    def _publish(self, route, report, headers, declare=True):
        kwargs = {}
        if declare:
            kwargs['declare'] = [route.queue]
        return self.producer.publish(
            report,
            exchange=route.exchange.name,
            routing_key=route.queue.routing_key,
            headers=headers,
            **kwargs,
        )

    def switch_binding(self, reason='shift rule migration'):
        """Move the active producer binding from the legacy to current route."""
        self.binding_history.append({
            'sequence': len(self.binding_history) + 1,
            'binding': 'legacy',
            'exchange': self.legacy.exchange.name,
            'routing_key': self.legacy.queue.routing_key,
            'rule_version': LEGACY_RULE,
        })
        self.binding_history.append({
            'sequence': len(self.binding_history) + 1,
            'binding': 'current',
            'exchange': self.current.exchange.name,
            'routing_key': self.current.queue.routing_key,
            'rule_version': CURRENT_RULE,
            'reason': reason,
        })

    def pending(self, route):
        """Return how many messages are still queued for *route*."""
        _, size, _ = route.queue(self.channel).queue_declare(passive=True)
        return size

    def interrupt_and_recover(self, route, report_id):
        """Receive *report_id* on *route*, drop the unacked delivery, recover.

        This models a process stopped between two routing receipts: the
        current-side delivery is received and its work record is written, but
        the acknowledgement never reaches the broker.  The transport restores
        the unacked delivery so the work can be finished after recovery.
        Deliveries received ahead of the target are held unacknowledged and
        restored with it.
        """
        queue = route.queue(self.channel)
        reader = self._reader(route)
        held = []
        target = None
        while True:
            message = queue.get(no_ack=False)
            if message is None:
                break
            entry = reader(message)
            held.append(message)
            if entry['report_id'] == report_id:
                target = entry
                self._record_ledger(entry)
                break
        if target is None:
            raise ArchiveError(
                f'{report_id!r} is not available on the {route.name} route',
            )
        self.interruptions.append({
            'report_id': report_id,
            'route': route.name,
            'received_delivery_tag': held[-1].delivery_tag,
            'held_unacked': len(held),
            'work_recorded': True,
            'acknowledged': False,
        })
        self.channel.qos.restore_unacked()
        return target['delivery_tag']

    def consume(self, route):
        """Consume every queued delivery for *route* using the real queue API."""
        reader = self._reader(route)
        queue = route.queue(self.channel)
        consumed = []
        while True:
            message = queue.get(no_ack=False)
            if message is None:
                break
            try:
                entry = reader(message)
            except ArchiveError as exc:
                self.rejected.append({
                    'route': route.name,
                    'error': str(exc),
                    'headers': dict(message.headers or {}),
                    'body': message.payload,
                    'delivery_tag': message.delivery_tag,
                })
                message.ack()
                continue
            message.ack()
            self.archives[route.generation].append(entry)
            self._record_ledger(entry)
            self._record_stats(entry)
            consumed.append(entry)
        return consumed

    @staticmethod
    def _reader(route):
        return (
            read_legacy_message
            if route.name == 'legacy'
            else read_current_message
        )

    def consume_legacy(self):
        return self.consume(self.legacy)

    def consume_current(self):
        return self.consume(self.current)

    def _record_ledger(self, entry):
        record = self.ledger.setdefault(entry['report_id'], {
            'report_id': entry['report_id'],
            'recorded_shift': entry['shift'],
            'rule_version': entry['rule_version'],
            'receipt': entry['receipt'],
            'consumptions': [],
        })
        consumption = {
            'generation': entry['generation'],
            'route': entry['route'],
            'shift': entry['shift'],
            'shift_source': entry['shift_source'],
            'rule_version': entry['rule_version'],
            'receipt': entry['receipt'],
            'binding': dict(entry['binding']),
            'delivery_tag': entry['delivery_tag'],
        }
        if consumption not in record['consumptions']:
            record['consumptions'].append(consumption)
        return record

    def _record_stats(self, entry):
        if entry['route'] != 'current':
            return
        if entry['shift_source'] != 'header':
            return
        if entry['rule_version'] != CURRENT_RULE:
            return
        if entry['rule']['schema'] != CURRENT_SCHEMA:
            return

        key = f"{entry['report_id']}|{entry['receipt']}"
        if key in self.stats['receipts']:
            self.stats['duplicates'].append({
                'report_id': entry['report_id'],
                'receipt': entry['receipt'],
                'delivery_tag': entry['delivery_tag'],
            })
            return

        self.stats['receipts'][key] = entry['delivery_tag']
        self.stats['counts'][entry['shift']] += 1
        self.stats['entries'].append({
            'report_id': entry['report_id'],
            'shift': entry['shift'],
            'shift_source': entry['shift_source'],
            'rule_version': entry['rule_version'],
            'report_schema': entry['header_schema'],
            'receipt': entry['receipt'],
            'delivery_tag': entry['delivery_tag'],
        })

    def _path(self, name):
        return self.output_dir / name

    def _write(self, name, payload):
        self._path(name).write_text(
            json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
            + '\n',
            encoding='utf-8',
        )

    def persist_generation(self, generation):
        self._write(
            f'generation-{generation}.json',
            self.archives[generation],
        )

    def reopen_generation(self, generation):
        return json.loads(
            self._path(f'generation-{generation}.json').read_text(
                encoding='utf-8',
            ),
        )

    def persist_ledger(self):
        self._write('ledger.json', self.ledger)

    def persist_stats(self):
        self._write('current-stats.json', self.stats)

    def persist_rejected(self):
        self._write('rejected.json', self.rejected)

    def persist_binding_history(self):
        self._write('binding-history.json', self.binding_history)

    def build(self):
        """Run the two-generation scenario and persist every output."""
        original = make_report(
            'R-001',
            shift=MORNING,
            rule_version=LEGACY_RULE,
            receipt='RCPT-001',
        )
        # The transition batch: body and transport header both say morning.
        headers = make_header(original, MORNING, LEGACY_RULE, LEGACY_SCHEMA)
        self.publish_legacy(original, headers)

        self.switch_binding()

        # The same original is re-sent after the binding switch.  The same
        # header mapping is intentionally reused: the legacy delivery that is
        # still queued must not observe this late mutation.
        headers.clear()
        headers.update(make_header(
            original, EVENING, CURRENT_RULE, CURRENT_SCHEMA,
        ))
        self.publish_current(original, headers)

        # Stays queued during the switch: the old archive never sees it.
        switch_report = make_report(
            'R-SWITCH',
            shift=MORNING,
            rule_version=LEGACY_RULE,
            receipt='RCPT-SWITCH',
        )
        self.publish_current(
            switch_report,
            make_header(
                switch_report, EVENING, CURRENT_RULE, CURRENT_SCHEMA,
            ),
        )

        # The same sender sends opposite, individually valid shifts through
        # the two routes.  The legacy receipt is consumed first; the current
        # receipt is left for recovery.
        dual_report = make_report(
            'R-DUAL',
            shift=MORNING,
            rule_version=LEGACY_RULE,
            receipt='RCPT-DUAL',
        )
        self.publish_legacy(
            dual_report,
            make_header(dual_report, MORNING, LEGACY_RULE, LEGACY_SCHEMA),
        )
        self.publish_current(
            dual_report,
            make_header(dual_report, EVENING, CURRENT_RULE, CURRENT_SCHEMA),
        )

        # The body says evening, but the header is not a current-version
        # header, so current statistics must not count it as evening.
        invalid_report = make_report(
            'R-BAD',
            shift=EVENING,
            rule_version=CURRENT_RULE,
            receipt='RCPT-BAD',
        )
        self.publish_current(
            invalid_report,
            make_header(invalid_report, EVENING, CURRENT_RULE, LEGACY_SCHEMA),
        )

        # Body and header both say evening.  The source still has to be the
        # header, not the coincidentally equal body.
        same_report = make_report(
            'R-SAME',
            shift=EVENING,
            rule_version=CURRENT_RULE,
            receipt='RCPT-SAME',
        )
        self.publish_current(
            same_report,
            make_header(same_report, EVENING, CURRENT_RULE, CURRENT_SCHEMA),
        )

        # A second current delivery of the same source receipt is archived,
        # but it is not an independent report for current statistics.
        self.publish_current(original, make_header(
            original, EVENING, CURRENT_RULE, CURRENT_SCHEMA,
        ))

        self.consume_legacy()
        self.persist_generation(1)
        self.persist_ledger()

        # Stop after the legacy receipt: the current-side receipt is received
        # but not acknowledged, then restored as unacked work.
        self.interrupt_and_recover(self.current, 'R-DUAL')

        self.consume_current()
        self.persist_generation(2)
        self.persist_ledger()
        self.persist_stats()
        self.persist_rejected()
        self.persist_binding_history()
        return self.summary()

    def summary(self):
        return {
            'output_dir': str(self.output_dir),
            'generation_1': self.archive_summary(1),
            'generation_2': self.archive_summary(2),
            'ledger': self.ledger,
            'current_stats': self.stats,
            'rejected': self.rejected,
            'binding_history': self.binding_history,
            'interruptions': self.interruptions,
        }

    def archive_summary(self, generation):
        entries = (
            self.reopen_generation(generation)
            if self._path(f'generation-{generation}.json').exists()
            else self.archives[generation]
        )
        return [
            {
                'report_id': entry['report_id'],
                'shift': entry['shift'],
                'shift_source': entry['shift_source'],
                'rule_version': entry['rule_version'],
                'receipt': entry['receipt'],
                'routing_key': entry['binding'].get('routing_key'),
            }
            for entry in entries
        ]


def run(output_dir, prefix=None):
    """Build the sample into *output_dir* and return its summary."""
    prefix = prefix or f'shift-archive-{uuid.uuid4().hex[:8]}'
    world = ArchiveWorld(output_dir, prefix=prefix)
    try:
        return world.build()
    finally:
        world.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--output',
        default='shift-archives',
        help='directory for the generated archive files',
    )
    parser.add_argument(
        '--prefix',
        default=None,
        help='broker entity prefix (defaults to a unique value)',
    )
    args = parser.parse_args(argv)
    summary = run(args.output, prefix=args.prefix)
    print(json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=False))


if __name__ == '__main__':
    main()
