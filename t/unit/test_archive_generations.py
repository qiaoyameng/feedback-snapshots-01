"""Regression tests for the two-generation shift archive sample.

These tests exercise the runnable sample in
:mod:`examples.archive_generations` with the real memory transport: messages
are published and consumed through Kombu, and the assertions cover the
archived values, their provenance, and their rule versions.
"""

from __future__ import annotations

import json

import pytest

from examples import archive_generations as sample
from kombu import Connection, Exchange, Producer, Queue
from kombu.transport import memory


@pytest.fixture
def world(tmp_path):
    instance = sample.ArchiveWorld(tmp_path / 'archives')
    try:
        yield instance
    finally:
        instance.close()


def build(world):
    return world.build()


def by_report(entries, report_id):
    return [entry for entry in entries if entry['report_id'] == report_id]


class test_TwoGenerationArchive:

    def test_legacy_archive_keeps_signed_values_after_rebinding(self, world):
        build(world)

        generation_1 = world.reopen_generation(1)
        original = by_report(generation_1, 'R-001')
        assert len(original) == 1
        entry = original[0]
        assert entry['shift'] == 'morning'
        assert entry['shift_source'] == 'body'
        assert entry['rule_version'] == sample.LEGACY_RULE
        assert entry['rule']['version'] == sample.LEGACY_RULE
        assert entry['rule']['shift_source'] == 'body'
        assert entry['receipt'] == 'RCPT-001'
        assert entry['binding']['routing_key'] == world.legacy.queue.routing_key
        assert entry['binding']['exchange'] == world.legacy.exchange.name

    def test_legacy_archive_keeps_transition_header_evidence(self, world):
        build(world)

        generation_1 = world.reopen_generation(1)
        for entry in generation_1:
            assert entry['header_shift'] == sample.MORNING
            assert entry['header_rule_version'] == sample.LEGACY_RULE

    def test_current_archive_uses_header_shift_and_rule(self, world):
        build(world)

        generation_2 = world.reopen_generation(2)
        original = by_report(generation_2, 'R-001')
        assert len(original) == 2
        for entry in original:
            assert entry['shift'] == 'evening'
            assert entry['shift_source'] == 'header'
            assert entry['rule_version'] == sample.CURRENT_RULE
            assert entry['rule']['shift_source'] == 'header'
            assert entry['receipt'] == 'RCPT-001'
            assert entry['body_shift'] == 'morning'
            assert entry['binding']['routing_key'] == (
                world.current.queue.routing_key
            )

    def test_reused_header_mapping_does_not_rewrite_legacy_delivery(self, world):
        build(world)

        generation_1 = by_report(world.reopen_generation(1), 'R-001')
        generation_2 = by_report(world.reopen_generation(2), 'R-001')
        assert generation_1[0]['shift'] == 'morning'
        assert generation_1[0]['shift_source'] == 'body'
        assert generation_2[0]['shift'] == 'evening'
        assert generation_2[0]['shift_source'] == 'header'

    def test_ledger_keeps_one_record_with_both_sources(self, world):
        build(world)

        ledger = json.loads(
            (world.output_dir / 'ledger.json').read_text(encoding='utf-8'),
        )
        record = ledger['R-001']
        assert record['report_id'] == 'R-001'
        assert record['recorded_shift'] == 'morning'
        assert record['rule_version'] == sample.LEGACY_RULE

        sources = {
            (item['route'], item['shift'], item['shift_source'])
            for item in record['consumptions']
        }
        assert ('legacy', 'morning', 'body') in sources
        assert ('current', 'evening', 'header') in sources

    def test_counterparty_receipt_interruption_keeps_one_record(self, world):
        build(world)

        ledger = json.loads(
            (world.output_dir / 'ledger.json').read_text(encoding='utf-8'),
        )
        record = ledger['R-DUAL']
        assert record['recorded_shift'] == 'morning'
        assert len(record['consumptions']) == 2
        assert record['consumptions'][0]['route'] == 'legacy'
        assert record['consumptions'][0]['shift'] == 'morning'
        assert record['consumptions'][0]['shift_source'] == 'body'
        assert record['consumptions'][0]['rule_version'] == sample.LEGACY_RULE
        assert record['consumptions'][1]['route'] == 'current'
        assert record['consumptions'][1]['shift'] == 'evening'
        assert record['consumptions'][1]['shift_source'] == 'header'
        assert record['consumptions'][1]['rule_version'] == sample.CURRENT_RULE

        interruption, = world.interruptions
        assert interruption['report_id'] == 'R-DUAL'
        assert interruption['route'] == 'current'
        assert interruption['acknowledged'] is False
        assert interruption['received_delivery_tag'] == (
            record['consumptions'][1]['delivery_tag']
        )

    def test_recovered_delivery_is_restored_to_the_current_archive(self, world):
        build(world)

        current = world.reopen_generation(2)
        recovered = by_report(current, 'R-DUAL')
        assert len(recovered) == 1
        assert recovered[0]['delivery_tag'] == (
            world.interruptions[0]['received_delivery_tag']
        )
        assert recovered[0]['shift'] == 'evening'
        assert recovered[0]['shift_source'] == 'header'

    def test_recovery_keeps_current_statistics_single_counted(self, world):
        build(world)

        stats = json.loads(
            (world.output_dir / 'current-stats.json').read_text(
                encoding='utf-8',
            ),
        )
        dual_entries = [
            entry for entry in stats['entries']
            if entry['report_id'] == 'R-DUAL'
        ]
        assert len(dual_entries) == 1
        assert dual_entries[0]['delivery_tag'] == (
            world.interruptions[0]['received_delivery_tag']
        )
        assert stats['counts'][sample.EVENING] == 4

    def test_message_queued_during_switch_is_not_in_old_archive(self, world):
        original = sample.make_report('R-001')
        headers = sample.make_header(
            original, sample.MORNING, sample.LEGACY_RULE,
            sample.LEGACY_SCHEMA,
        )
        world.publish_legacy(original, headers)
        world.switch_binding()

        pending = sample.make_report('R-PENDING')
        world.publish_current(
            pending,
            sample.make_header(
                pending, sample.EVENING, sample.CURRENT_RULE,
                sample.CURRENT_SCHEMA,
            ),
        )
        assert world.pending(world.current) == 1

        world.consume_legacy()
        world.persist_generation(1)
        reopened = world.reopen_generation(1)
        assert [entry['report_id'] for entry in reopened] == ['R-001']

        world.consume_current()
        world.persist_generation(2)
        current = world.reopen_generation(2)
        assert [entry['report_id'] for entry in current] == ['R-PENDING']

    def test_only_valid_independent_current_reports_count(self, world):
        build(world)

        stats = json.loads(
            (world.output_dir / 'current-stats.json').read_text(
                encoding='utf-8',
            ),
        )
        assert stats['counts'] == {sample.MORNING: 0, sample.EVENING: 4}
        counted = {entry['report_id'] for entry in stats['entries']}
        assert counted == {'R-001', 'R-SWITCH', 'R-DUAL', 'R-SAME'}
        assert 'R-BAD' not in counted
        for entry in stats['entries']:
            assert entry['shift'] == sample.EVENING
            assert entry['shift_source'] == 'header'
            assert entry['rule_version'] == sample.CURRENT_RULE
            assert entry['report_schema'] == sample.CURRENT_SCHEMA

        entries_by_report = {
            entry['report_id']: entry for entry in stats['entries']
        }
        assert stats['receipts'] == {
            '{}|{}'.format(report_id, entry['receipt']): entry['delivery_tag']
            for report_id, entry in entries_by_report.items()
        }

        assert stats['duplicates'] == [
            {
                'report_id': 'R-001',
                'receipt': 'RCPT-001',
                'delivery_tag': stats['duplicates'][0]['delivery_tag'],
            },
        ]

    def test_matching_body_does_not_mask_header_source(self, world):
        build(world)

        generation_2 = by_report(world.reopen_generation(2), 'R-SAME')
        assert len(generation_2) == 1
        entry = generation_2[0]
        assert entry['body_shift'] == entry['shift'] == 'evening'
        assert entry['shift_source'] == 'header'

    def test_invalid_header_is_rejected_with_its_own_evidence(self, world):
        build(world)

        rejected = json.loads(
            (world.output_dir / 'rejected.json').read_text(encoding='utf-8'),
        )
        assert len(rejected) == 1
        record = rejected[0]
        assert record['route'] == 'current'
        assert record['headers']['report_id'] == 'R-BAD'
        assert record['headers']['report_schema'] == sample.LEGACY_SCHEMA
        assert record['body']['shift'] == sample.EVENING
        assert 'schema' in record['error']

    def test_binding_history_records_both_active_rules(self, world):
        build(world)

        history = json.loads(
            (world.output_dir / 'binding-history.json').read_text(
                encoding='utf-8',
            ),
        )
        assert [item['binding'] for item in history] == ['legacy', 'current']
        assert [item['rule_version'] for item in history] == [
            sample.LEGACY_RULE, sample.CURRENT_RULE,
        ]
        assert [item['routing_key'] for item in history] == [
            world.legacy.queue.routing_key,
            world.current.queue.routing_key,
        ]


class test_PublicationIsolation:

    def test_producer_does_not_retain_caller_headers(self):
        connection = Connection('memory://')
        try:
            channel = connection.channel()
            exchange = Exchange('isolation', type='direct')
            legacy = Queue('isolation.legacy', exchange, routing_key='legacy')
            current = Queue('isolation.current', exchange, routing_key='current')
            legacy(channel).declare()
            current(channel).declare()
            producer = Producer(channel, serializer='json')

            headers = {'shift': 'morning'}
            producer.publish(
                {'shift': 'morning'},
                exchange=exchange,
                routing_key='legacy',
                headers=headers,
            )
            headers['shift'] = 'evening'
            producer.publish(
                {'shift': 'morning'},
                exchange=exchange,
                routing_key='current',
                headers=headers,
            )

            legacy_message = legacy(channel).get(no_ack=True)
            current_message = current(channel).get(no_ack=True)
            assert legacy_message.headers['shift'] == 'morning'
            assert current_message.headers['shift'] == 'evening'
        finally:
            connection.close()

    def test_republishing_prepared_message_keeps_earlier_provenance(self):
        connection = Connection('memory://')
        try:
            channel = connection.channel()
            exchange = Exchange('prepared', type='direct')
            legacy = Queue('prepared.legacy', exchange, routing_key='legacy')
            current = Queue('prepared.current', exchange, routing_key='current')
            legacy(channel).declare()
            current(channel).declare()

            original = channel.prepare_message(
                '{"shift": "morning"}',
                content_type='application/json',
                content_encoding='utf-8',
                headers={'shift': 'morning'},
                properties={},
            )
            channel.basic_publish(
                original, exchange=exchange.name, routing_key='legacy',
            )
            channel.basic_publish(
                original, exchange=exchange.name, routing_key='current',
            )

            legacy_message = legacy(channel).get(no_ack=True)
            current_message = current(channel).get(no_ack=True)
            assert legacy_message.headers == {'shift': 'morning'}
            assert legacy_message.delivery_info['routing_key'] == 'legacy'
            assert legacy_message.body == b'{"shift": "morning"}'
            assert current_message.headers == {'shift': 'morning'}
            assert current_message.delivery_info['routing_key'] == 'current'
            assert current_message.body == b'{"shift": "morning"}'
            assert original['body'] == '{"shift": "morning"}'
        finally:
            connection.close()

    def test_republishing_does_not_share_delivery_info(self):
        connection = Connection('memory://')
        try:
            channel = connection.channel()
            exchange = Exchange('delivery', type='direct')
            legacy = Queue('delivery.legacy', exchange, routing_key='legacy')
            current = Queue('delivery.current', exchange, routing_key='current')
            legacy(channel).declare()
            current(channel).declare()

            prepared = channel.prepare_message(
                'payload', content_type='text/plain', properties={},
            )
            channel.basic_publish(
                prepared, exchange=exchange.name, routing_key='legacy',
            )
            channel.basic_publish(
                prepared, exchange=exchange.name, routing_key='current',
            )

            legacy_message = legacy(channel).get(no_ack=True)
            current_message = current(channel).get(no_ack=True)
            legacy_message.delivery_info['routing_key'] = 'tampered'
            assert current_message.delivery_info['routing_key'] == 'current'
        finally:
            connection.close()


class test_SampleEntryPoint:

    def test_run_writes_all_outputs(self, tmp_path):
        output = tmp_path / 'sample'
        summary = sample.run(str(output), prefix='sample-entrypoint')

        for name in (
            'generation-1.json',
            'generation-2.json',
            'ledger.json',
            'current-stats.json',
            'rejected.json',
            'binding-history.json',
        ):
            assert (output / name).is_file()

        assert summary['generation_1']
        assert summary['generation_2']
        assert summary['current_stats']['counts'][sample.EVENING] == 4

    def test_sample_works_without_manual_broker_setup(self, tmp_path):
        # The sample must be runnable against the bundled memory transport.
        connection = Connection('memory://')
        assert isinstance(connection.transport, memory.Transport)
        connection.close()
