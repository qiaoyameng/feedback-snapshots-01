from __future__ import annotations

import json
from decimal import Decimal

import pytest

from examples.decimal_settlement import (
    SettlementBook,
    archive_message,
    consume,
    demo,
    make_exchange,
    message_from_archive,
    observations_from_archive,
    observations_from_message,
    read_archive,
    read_both_ways,
    recompute_report,
    write_archive,
)
from kombu import Connection
from kombu.transport import memory

pytestmark = pytest.mark.usefixtures('reset_memory_transport')


@pytest.fixture(autouse=True)
def reset_memory_transport():
    memory.Channel.queues.clear()
    memory.Transport.global_state.clear()
    yield
    memory.Channel.queues.clear()
    memory.Transport.global_state.clear()


def ticket(
    event_id,
    ticket_id,
    *,
    issue_id=None,
    amount,
    declared_scale=None,
    declared_format=None,
    allocations=None,
    original=None,
):
    body = {
        'event_id': event_id,
        'ticket_id': ticket_id,
        'issue_id': issue_id or f'issue-{ticket_id}',
        'amount': amount,
        'original_value': amount if original is None else original,
        'allocations': allocations or {
            'payment-batch': 'batch-1',
            'shift': 'shift-1',
        },
    }
    if declared_scale is not None:
        body['declared_scale'] = declared_scale
    if declared_format is not None:
        body['declared_format'] = declared_format
    return body


def publish(uri, exchange, queue, payloads):
    with Connection(uri) as connection:
        producer = connection.Producer(serializer='json')
        for payload in payloads:
            producer.publish(
                payload,
                exchange=exchange,
                routing_key=exchange.name,
                declare=[queue],
            )


def receive(uri, queue, count):
    with Connection(uri) as connection:
        return consume(connection, queue, count)


def settle_bodies(bodies):
    book = SettlementBook()
    for batch in bodies:
        book.settle_many(batch)
    return book


def test_two_independent_half_cent_tickets_book_one_cent_once():
    exchange, queue = make_exchange('independent')
    payloads = [
        ticket(
            'event-decimal', 'ticket-decimal', issue_id='issue-decimal',
            amount=Decimal('0.0050'), declared_scale=4,
        ),
        ticket(
            'event-text', 'ticket-text', issue_id='issue-text',
            amount='0.005', declared_scale=3,
        ),
    ]
    publish('memory:///', exchange, queue, payloads)
    messages = receive('memory:///', queue, 2)

    observations = [
        observation
        for message in messages
        for observation in observations_from_message(message)
    ]
    assert [item.amount_type for item in observations] == ['Decimal', 'str']
    assert [item.value_scale for item in observations] == [4, 3]
    assert [item.original_representation for item in observations] == [
        'decimal', 'text',
    ]
    assert observations[0].amount.as_tuple() == Decimal('0.0050').as_tuple()
    assert observations[1].amount == Decimal('0.005')

    book = settle_bodies([
        observations_from_message(message) for message in messages
    ])
    batch = book.group_total('payment-batch', 'batch-1')
    assert batch.original_total == Decimal('0.0100')
    assert batch.booked_total == Decimal('0.01')
    assert batch.ticket_count == 2
    assert book.group_total('shift', 'shift-1').booked_total == Decimal('0.01')
    assert book.tickets['ticket-decimal'].original_text == '0.0050'
    assert book.tickets['ticket-text'].original_text == '0.005'
    assert book.quarantine == []


def test_missing_issued_scale_is_quarantined_alone():
    exchange, queue = make_exchange('missing-scale')
    payloads = [
        ticket(
            'event-decimal', 'ticket-decimal',
            amount=Decimal('0.0050'), declared_scale=4,
        ),
        ticket('event-text', 'ticket-text', amount='0.005',
               declared_scale=3),
        ticket('event-noscale', 'ticket-noscale', amount='0.005'),
    ]
    publish('memory:///', exchange, queue, payloads)
    messages = receive('memory:///', queue, 3)

    book = settle_bodies(
        observations_from_message(message) for message in messages
    )
    assert set(book.tickets) == {'ticket-decimal', 'ticket-text'}
    assert len(book.quarantine) == 1
    rejected = book.quarantine[0]
    assert rejected.ticket_id == 'ticket-noscale'
    assert 'scale is missing' in rejected.reason
    assert book.group_total(
        'payment-batch', 'batch-1',
    ).booked_total == Decimal('0.01')
    assert book.group_total(
        'shift', 'shift-1',
    ).booked_total == Decimal('0.01')


def test_transitional_wrong_format_declaration_is_quarantined_alone():
    exchange, queue = make_exchange('wrong-format')
    payloads = [
        ticket(
            'event-decimal', 'ticket-decimal',
            amount=Decimal('0.0050'), declared_scale=4,
            declared_format='decimal',
        ),
        ticket(
            'event-text', 'ticket-text', amount='0.005',
            declared_scale=3, declared_format='decimal',
        ),
        ticket(
            'event-good-text', 'ticket-good-text', amount='0.005',
            declared_scale=3, declared_format='text',
        ),
    ]
    publish('memory:///', exchange, queue, payloads)
    messages = receive('memory:///', queue, 3)

    observations = [
        observation
        for message in messages
        for observation in observations_from_message(message)
    ]
    wrong = next(o for o in observations if o.ticket_id == 'ticket-text')
    assert wrong.amount_type == 'str'
    assert wrong.original_representation == 'text'
    assert wrong.value_scale == 3
    assert 'declared format' in wrong.problem

    # Legacy JSON readers can still decode the payload; only this producer's
    # ticket is withheld from settlement.
    legacy = next(
        message
        for message in messages
        if message.payload['ticket_id'] == 'ticket-text'
    )
    assert isinstance(legacy.payload['amount'], str)
    assert legacy.payload['amount'] == '0.005'
    assert b'"amount": "0.005"' in (
        legacy.body if isinstance(legacy.body, bytes)
        else legacy.body.encode()
    )

    book = settle_bodies([observations])
    assert set(book.tickets) == {'ticket-decimal', 'ticket-good-text'}
    assert [item.ticket_id for item in book.quarantine] == ['ticket-text']
    assert book.tickets['ticket-decimal'].original_text == '0.0050'
    assert book.tickets['ticket-good-text'].original_text == '0.005'


def test_resend_with_changed_scale_keeps_first_allocation_and_precision():
    exchange, queue = make_exchange('resend')
    original = ticket(
        'event-original', 'ticket-original', issue_id='issue-shared',
        amount=Decimal('0.0050'), declared_scale=4,
    )
    # The resend carries the same signed issue id, but a new event and a
    # literal scale that no longer matches the original declaration.
    resend = ticket(
        'event-resend', 'ticket-original', issue_id='issue-shared',
        amount=Decimal('0.005'), declared_scale=3,
    )
    publish('memory:///', exchange, queue, [original, resend])
    messages = receive('memory:///', queue, 2)
    observations = [
        observation
        for message in messages
        for observation in observations_from_message(message)
    ]

    book = settle_bodies([observations])
    assert observations[1].value_scale == 3
    assert list(book.tickets) == ['ticket-original']
    assert book.tickets['ticket-original'].original_text == '0.0050'
    assert book.tickets['ticket-original'].value_scale == 4
    assert book.tickets['ticket-original'].declared_scale == 4
    assert book.group_total(
        'payment-batch', 'batch-1',
    ).booked_total == Decimal('0.01')
    assert book.quarantine == []


def test_independent_equal_ticket_only_changes_its_own_allocation():
    exchange, queue = make_exchange('independent-groups')
    original = ticket(
        'event-original', 'ticket-original', issue_id='issue-original',
        amount=Decimal('0.0050'), declared_scale=4,
        allocations={'payment-batch': 'batch-1', 'shift': 'shift-1'},
    )
    separate = ticket(
        'event-separate', 'ticket-separate', issue_id='issue-separate',
        amount=Decimal('0.0050'), declared_scale=4,
        allocations={'payment-batch': 'batch-2'},
    )
    publish('memory:///', exchange, queue, [original, separate])
    messages = receive('memory:///', queue, 2)

    first = SettlementBook()
    first.settle_many(observations_from_message(messages[0]))
    before_batch = first.group_total('payment-batch', 'batch-1')
    before_shift = first.group_total('shift', 'shift-1')

    first.settle_many(observations_from_message(messages[1]))
    after_batch = first.group_total('payment-batch', 'batch-1')
    after_shift = first.group_total('shift', 'shift-1')

    assert after_batch == before_batch
    assert after_batch.ticket_ids == ('ticket-original',)
    assert after_batch.booked_total == Decimal('0.01')
    assert after_shift == before_shift
    assert after_shift.ticket_ids == ('ticket-original',)
    assert first.group_total(
        'payment-batch', 'batch-2',
    ).ticket_ids == ('ticket-separate',)
    assert first.group_total(
        'payment-batch', 'batch-2',
    ).booked_total == Decimal('0.01')
    assert first.tickets['ticket-original'].original_text == '0.0050'
    assert first.tickets['ticket-separate'].original_text == '0.0050'
    assert first.tickets['ticket-separate'].value_scale == 4


def test_positive_and_negative_signed_zero_replay_to_zero():
    exchange, queue = make_exchange('signed-zero')
    payloads = [
        ticket(
            'event-positive', 'ticket-positive',
            amount=Decimal('0.000'), declared_scale=3,
        ),
        ticket(
            'event-negative', 'ticket-negative',
            amount=Decimal('-0.000'), declared_scale=3,
        ),
    ]
    publish('memory:///', exchange, queue, payloads)
    messages = receive('memory:///', queue, 2)

    observations = [
        observation
        for message in messages
        for observation in observations_from_message(message)
    ]
    assert [(item.amount_type, item.value_scale, item.original_scale,
             item.original_representation) for item in observations] == [
        ('Decimal', 3, 3, 'decimal'),
        ('Decimal', 3, 3, 'decimal'),
    ]
    assert observations[0].amount.as_tuple().sign == 0
    assert observations[1].amount.as_tuple().sign == 1
    assert observations[1].wire_value == '{"__type__":"decimal","__value__":"-0.000"}'

    book = settle_bodies([observations])
    batch = book.group_total('payment-batch', 'batch-1')
    assert batch.original_total == Decimal('0.000')
    assert batch.original_total.as_tuple().sign == 0
    assert batch.booked_total == Decimal('0.00')
    assert batch.booked_total.as_tuple().sign == 0
    assert book.tickets['ticket-negative'].original_text == '-0.000'


def test_text_signed_zero_preserves_sign_and_books_zero(tmp_path):
    exchange, queue = make_exchange('text-signed-zero')
    payloads = [
        ticket(
            'event-text-negative', 'ticket-text-negative',
            amount='-0.000', declared_scale=3, declared_format='text',
        ),
    ]
    publish('memory:///', exchange, queue, payloads)
    messages = receive('memory:///', queue, 1)

    observation = observations_from_message(messages[0])[0]
    assert observation.amount_type == 'str'
    assert observation.original_representation == 'text'
    assert observation.value_scale == 3
    assert observation.amount.as_tuple().sign == 1
    book = settle_bodies([[observation]])
    assert book.tickets['ticket-text-negative'].original_text == '-0.000'
    assert book.group_total(
        'payment-batch', 'batch-1',
    ).booked_total == Decimal('0.00')

    archived = archive_message(messages[0])
    live, direct = read_both_ways(archived)
    assert live[0].original_representation == 'text'
    assert direct[0].amount_type == 'str'
    assert direct[0].amount == Decimal('-0.000')
    assert direct[0].amount.as_tuple().sign == 1


def test_opposite_half_cents_cancel_and_keep_their_own_signs():
    exchange, queue = make_exchange('cancel')
    payloads = [
        ticket(
            'event-positive', 'ticket-positive',
            amount=Decimal('0.005'), declared_scale=3,
        ),
        ticket(
            'event-negative', 'ticket-negative',
            amount=Decimal('-0.005'), declared_scale=3,
        ),
    ]
    publish('memory:///', exchange, queue, payloads)
    messages = receive('memory:///', queue, 2)

    book = settle_bodies(
        observations_from_message(message) for message in messages
    )
    batch = book.group_total('payment-batch', 'batch-1')
    assert batch.original_total == Decimal('0.000')
    assert batch.booked_total == Decimal('0.00')
    assert book.tickets['ticket-positive'].original_text == '0.005'
    assert book.tickets['ticket-negative'].original_text == '-0.005'


def test_archive_can_be_read_back_through_both_paths(tmp_path):
    exchange, queue = make_exchange('archive')
    payloads = [
        ticket(
            'event-decimal', 'ticket-decimal',
            amount=Decimal('0.0050'), declared_scale=4,
        ),
        ticket(
            'event-text', 'ticket-text', amount='0.005', declared_scale=3,
        ),
        ticket('event-noscale', 'ticket-noscale', amount='0.005'),
    ]
    publish('memory:///', exchange, queue, payloads)
    messages = receive('memory:///', queue, 3)
    path = write_archive(tmp_path / 'settlement.json', messages)
    archive = read_archive(path)

    live_book = SettlementBook()
    archive_book = SettlementBook()
    for item in archive:
        live, direct = read_both_ways(item)
        assert live == direct
        live_book.settle_many(live)
        archive_book.settle_many(direct)

    assert live_book.report() == archive_book.report()
    assert live_book.group_total(
        'payment-batch', 'batch-1',
    ).booked_total == Decimal('0.01')
    assert [item.ticket_id for item in live_book.quarantine] == [
        'ticket-noscale'
    ]

    # The text ticket remains a text observation even after archival replay.
    text_item = next(
        item for item in archive
        if json.loads(item['body'])['ticket_id'] == 'ticket-text'
    )
    text_observation = observations_from_archive(text_item)[0]
    assert text_observation.amount_type == 'str'
    assert text_observation.amount == Decimal('0.005')
    assert text_observation.original_representation == 'text'


def test_two_archives_and_two_readers_agree_on_signed_zero(tmp_path):
    exchange, queue = make_exchange('two-archives')
    payloads = [
        ticket(
            'event-positive', 'ticket-positive',
            amount=Decimal('0.005'), declared_scale=3,
        ),
        ticket(
            'event-negative', 'ticket-negative',
            amount=Decimal('-0.005'), declared_scale=3,
        ),
        ticket(
            'event-signed-zero', 'ticket-signed-zero',
            amount=Decimal('-0.000'), declared_scale=3,
        ),
    ]
    publish('memory:///', exchange, queue, payloads)
    messages = receive('memory:///', queue, 3)

    # Two independently written archives of the same consumed deliveries.
    first_path = write_archive(tmp_path / 'first.json', messages)
    second_path = write_archive(tmp_path / 'second.json', messages)
    archives = [read_archive(first_path), read_archive(second_path)]
    assert archives[0] == archives[1]

    readers = {'live-message': [], 'archive': []}
    for archive in archives:
        one = SettlementBook()
        two = SettlementBook()
        for item in archive:
            live, direct = read_both_ways(item)
            one.settle_many(live)
            two.settle_many(direct)
        readers['live-message'].append(one)
        readers['archive'].append(two)

    reports = {
        name: [book.report() for book in books]
        for name, books in readers.items()
    }
    assert reports['live-message'] == reports['archive']
    assert reports['live-message'][0] == reports['live-message'][1]
    assert reports['archive'][0] == reports['archive'][1]

    report = reports['live-message'][0]
    positive = report['tickets']['ticket-positive']
    negative = report['tickets']['ticket-negative']
    signed_zero = report['tickets']['ticket-signed-zero']
    assert Decimal(positive['amount']) + Decimal(negative[
        'amount'
    ]) == Decimal('0.000')
    assert positive['original_sign'] == 0
    assert negative['original_sign'] == 1
    assert signed_zero['amount'] == '-0.000'
    assert signed_zero['original_sign'] == 1
    assert signed_zero['scale'] == 3
    assert report['groups']['payment-batch']['batch-1'][
        'booked_total'
    ] == '0.00'


def test_report_recomputes_from_archive_and_stays_stable():
    exchange, queue = make_exchange('recompute')
    payloads = [
        ticket(
            'event-positive', 'ticket-positive',
            amount=Decimal('0.005'), declared_scale=3,
        ),
        ticket(
            'event-negative', 'ticket-negative',
            amount=Decimal('-0.005'), declared_scale=3,
        ),
    ]
    publish('memory:///', exchange, queue, payloads)
    messages = receive('memory:///', queue, 2)
    archive = [archive_message(message) for message in messages]

    first = SettlementBook()
    for item in archive:
        first.settle_many(observations_from_archive(item))
    first_report = first.report()

    # Re-reading the already-issued archive must not change the report.
    for item in archive:
        first.settle_many(observations_from_archive(item))
    assert first.report() == first_report

    second = SettlementBook()
    for item in archive:
        second.settle_many(observations_from_archive(item))
    second_report = second.report()

    assert first_report == second_report
    assert first_report['groups'] == recompute_report(first_report)
    assert first_report['groups']['payment-batch']['batch-1'][
        'booked_total'
    ] == '0.00'
    assert first_report['tickets']['ticket-negative']['original_sign'] == 1


def test_demo_uses_real_transport_and_reports_one_cent():
    report = demo()
    assert report['demo']['batch_total'] == '0.01'
    assert report['groups']['payment-batch']['batch-1'][
        'booked_total'
    ] == '0.01'
    assert report['groups']['shift']['shift-1']['booked_total'] == '0.01'
    assert [item['ticket_id'] for item in report['quarantine']] == [
        'ticket-unscaled'
    ]
    assert '"decimal"' in report['demo']['wire_bodies'][0]
    assert '"amount": "0.005"' in report['demo']['wire_bodies'][1]


def test_archived_message_rebuilds_the_decoded_payload():
    exchange, queue = make_exchange('rebuild')
    payload = ticket(
        'event-decimal', 'ticket-decimal', amount=Decimal('0.0050'),
        declared_scale=4,
    )
    publish('memory:///', exchange, queue, [payload])
    message = receive('memory:///', queue, 1)[0]

    rebuilt = message_from_archive(archive_message(message))
    assert rebuilt.payload == message.payload
    assert rebuilt.content_type == 'application/json'
    assert isinstance(rebuilt.payload['amount'], Decimal)
    assert rebuilt.payload['amount'].as_tuple().exponent == -4
