from __future__ import annotations

import pytest

from backfill import (
    Envelope,
    EnvelopeError,
    Ledger,
    MessageStatus,
)


def main(message_id, counter, batch_no, value):
    return Envelope(message_id, counter, batch_no, 'main', value=value)


def correction(message_id, counter, batch_no, value=None, delta=None):
    return Envelope(
        message_id, counter, batch_no, 'correction',
        value=value, delta=delta,
    )


@pytest.fixture
def ledger(tmp_path):
    with Ledger(tmp_path / 'ledger.sqlite') as ledger:
        yield ledger


class test_batch_numbers_are_per_counter:

    def test_same_batch_number_keeps_both_counters_apart(self, ledger):
        ledger.receive(main('A-M1', '甲', 'M1', 4))
        ledger.receive(main('B-M1', '乙', 'M1', 6))

        assert ledger.fact('甲', 'M1').value == 4
        assert ledger.fact('乙', 'M1').value == 6

    def test_correction_only_changes_its_own_counter(self, ledger):
        ledger.receive(main('A-M1', '甲', 'M1', 4))
        ledger.receive(main('B-M1', '乙', 'M1', 6))

        ledger.receive(correction('A-C1', '甲', 'M1', value=5))

        assert ledger.fact('甲', 'M1').value == 5
        assert ledger.fact('乙', 'M1').value == 6

    def test_ack_on_one_counter_does_not_settle_the_other(self, ledger):
        ledger.record_transport_ack(main('A-M1', '甲', 'M1', 4))
        ledger.receive(main('B-M1', '乙', 'M1', 6))

        assert ledger.fact('甲', 'M1') is None
        assert ledger.fact('乙', 'M1').value == 6

    def test_two_transport_acks_do_not_stand_in_for_a_posting(self, ledger):
        ledger.record_transport_ack(main('A-M1', '甲', 'M1', 4))
        ledger.record_transport_ack(main('B-M1', '乙', 'M1', 6))
        ledger.receive(main('B-M1', '乙', 'M1', 6))

        assert ledger.message('A-M1').acknowledged is True
        assert ledger.message('A-M1').status is MessageStatus.ACK_ONLY
        assert ledger.fact('甲', 'M1') is None
        assert [(row.counter, row.value)
                for row in ledger.issue_daily('2026-12-12')] == [('乙', 6)]

    def test_report_never_borrows_the_other_counters_value(self, ledger):
        ledger.receive(main('B-M1', '乙', 'M1', 6))
        ledger.issue_daily('2026-12-12')

        with pytest.raises(KeyError):
            ledger.message('A-M1')
        assert ledger.fact('甲', 'M1') is None
        assert [row.counter for row in ledger.daily_report('2026-12-12')] == [
            '乙',
        ]

    def test_each_counter_has_exactly_one_receipt(self, ledger):
        ledger.receive(main('A-M1', '甲', 'M1', 4))
        ledger.receive(main('B-M1', '乙', 'M1', 6))

        assert ledger.receipt('甲', 'M1').receipt_id == 'RCPT:甲:M1'
        assert ledger.receipt('乙', 'M1').receipt_id == 'RCPT:乙:M1'
        assert len(ledger.receipts()) == 2
        assert [r.counter for r in ledger.receipts('甲')] == ['甲']


class test_corrections_wait_for_their_main:

    def test_late_correction_waits_and_applies_once_the_main_arrives(
            self, ledger):
        late = ledger.receive(correction('A-LATE', '甲', 'M1', value=5))

        assert late.applied is False
        assert late.message.status is MessageStatus.AWAITING_PAIR
        assert ledger.fact('甲', 'M1') is None
        assert [m.message_id for m in ledger.awaiting_pair()] == ['A-LATE']

        arrived = ledger.receive(main('A-M1', '甲', 'M1', 4))

        assert arrived.applied is True
        assert arrived.paired == 1
        assert ledger.fact('甲', 'M1').value == 5
        assert ledger.message('A-LATE').status is MessageStatus.POSTED
        assert ledger.awaiting_pair() == []

    def test_waiting_correction_does_not_touch_another_counter(self, ledger):
        ledger.receive(main('B-M1', '乙', 'M1', 6))

        late = ledger.receive(correction('A-LATE', '甲', 'M1', value=5))

        assert late.message.status is MessageStatus.AWAITING_PAIR
        assert ledger.fact('乙', 'M1').value == 6
        assert ledger.fact('甲', 'M1') is None

    def test_corrections_waiting_before_the_main_apply_in_arrival_order(
            self, ledger):
        ledger.receive(correction('A-LATE-1', '甲', 'M1', delta=1))
        ledger.receive(correction('A-LATE-2', '甲', 'M1', delta=2))

        arrived = ledger.receive(main('A-M1', '甲', 'M1', 4))

        assert arrived.paired == 2
        assert ledger.fact('甲', 'M1').value == 7
        assert [m.status for m in ledger.messages('甲', 'M1')] == [
            MessageStatus.POSTED, MessageStatus.POSTED, MessageStatus.POSTED,
        ]

    def test_absolute_correction_replaces_the_value(self, ledger):
        ledger.receive(main('A-M1', '甲', 'M1', 4))
        ledger.receive(correction('A-C1', '甲', 'M1', value=5))
        ledger.receive(correction('A-C2', '甲', 'M1', value=9))

        assert ledger.fact('甲', 'M1').value == 9
        assert ledger.fact('甲', 'M1').version == 3


class test_redelivery_is_idempotent:

    def test_duplicate_main_is_not_applied_twice(self, ledger):
        first = ledger.receive(main('A-M1', '甲', 'M1', 4))
        again = ledger.receive(main('A-M1', '甲', 'M1', 4))

        assert first.applied is True
        assert again.applied is False
        assert again.duplicate is True
        assert ledger.fact('甲', 'M1').value == 4
        assert ledger.fact('甲', 'M1').version == 1
        assert ledger.message('A-M1').deliveries == 2

    def test_a_second_main_never_overwrites_the_receipt(self, ledger):
        ledger.receive(main('A-M1', '甲', 'M1', 4))

        second = ledger.receive(main('A-M2', '甲', 'M1', 99))

        assert second.applied is False
        assert second.duplicate is True
        assert second.message.status is MessageStatus.ACK_ONLY
        assert second.message.duplicate_of == 'RCPT:甲:M1'
        assert ledger.fact('甲', 'M1').value == 4
        assert ledger.fact('甲', 'M1').version == 1

    def test_duplicate_correction_is_not_applied_twice(self, ledger):
        ledger.receive(main('A-M1', '甲', 'M1', 4))
        ledger.receive(correction('A-C1', '甲', 'M1', value=5))

        again = ledger.receive(correction('A-C1', '甲', 'M1', value=5))

        assert again.applied is False
        assert again.duplicate is True
        assert ledger.fact('甲', 'M1').value == 5
        assert ledger.fact('甲', 'M1').version == 2

    def test_replay_after_a_posted_but_unacknowledged_delivery(self, ledger):
        ledger.receive(main('A-M1', '甲', 'M1', 4))
        crash = ledger.receive(
            correction('A-C1', '甲', 'M1', value=5), acknowledge=False)

        assert crash.message.status is MessageStatus.POSTED
        assert crash.message.acknowledged is False
        assert ledger.fact('甲', 'M1').value == 5

        replay = ledger.receive(correction('A-C1', '甲', 'M1', value=5))

        assert replay.applied is False
        assert replay.message.acknowledged is True
        assert ledger.fact('甲', 'M1').value == 5
        assert ledger.fact('甲', 'M1').version == 2

    def test_replay_of_a_waiting_correction_does_not_queue_it_twice(
            self, ledger):
        ledger.receive(correction('A-LATE', '甲', 'M1', value=5))
        ledger.receive(correction('A-LATE', '甲', 'M1', value=5))

        arrived = ledger.receive(main('A-M1', '甲', 'M1', 4))

        assert arrived.paired == 1
        assert ledger.fact('甲', 'M1').value == 5

    def test_a_message_id_cannot_move_to_another_counter(self, ledger):
        ledger.receive(main('A-M1', '甲', 'M1', 4))

        with pytest.raises(EnvelopeError, match='already received'):
            ledger.receive(main('A-M1', '乙', 'M1', 6))

        assert ledger.fact('乙', 'M1') is None
        assert ledger.fact('甲', 'M1').value == 4


class test_audit_trail:

    def test_transport_and_posting_are_recorded_separately(self, ledger):
        ledger.record_transport_ack(main('A-M1', '甲', 'M1', 4))

        acked = ledger.message('A-M1')
        assert acked.acknowledged is True
        assert acked.status is MessageStatus.ACK_ONLY
        assert ledger.fact('甲', 'M1') is None

        ledger.receive(main('A-M1', '甲', 'M1', 4))

        posted = ledger.message('A-M1')
        assert posted.acknowledged is True
        assert posted.status is MessageStatus.POSTED
        assert [event.event_type for event in ledger.events('A-M1')] == [
            'transport_ack', 'main_posted',
        ]

    def test_awaiting_pair_is_visible_in_the_trail(self, ledger):
        ledger.receive(correction('A-LATE', '甲', 'M1', value=5))

        events = ledger.events('A-LATE')
        assert [event.event_type for event in events] == [
            'transport_ack', 'awaiting_pair',
        ]
        assert events[-1].counter == '甲'

    def test_duplicate_is_annotated_with_the_previous_status(self, ledger):
        ledger.receive(main('A-M1', '甲', 'M1', 4))
        ledger.receive(main('A-M1', '甲', 'M1', 4))

        duplicate = ledger.events('A-M1')[-1]
        assert duplicate.event_type == 'duplicate'
        assert duplicate.detail == 'already posted'

    def test_paired_event_names_the_correction(self, ledger):
        ledger.receive(correction('A-LATE', '甲', 'M1', value=5))
        ledger.receive(main('A-M1', '甲', 'M1', 4))

        paired = [event for event in ledger.events()
                  if event.event_type == 'paired']
        assert [event.detail for event in paired] == ['A-LATE']


class test_daily_reports:

    def test_report_is_a_snapshot_of_both_counters(self, ledger):
        ledger.receive(main('A-M1', '甲', 'M1', 4))
        ledger.receive(main('B-M1', '乙', 'M1', 6))

        rows = ledger.issue_daily('2026-12-12')

        assert [(row.counter, row.value) for row in rows] == [
            ('乙', 6), ('甲', 4),
        ]

    def test_issued_report_survives_later_corrections(self, ledger):
        ledger.receive(main('A-M1', '甲', 'M1', 4))
        ledger.receive(main('B-M1', '乙', 'M1', 6))
        ledger.issue_daily('2026-12-12')

        ledger.receive(correction('A-C1', '甲', 'M1', value=5))

        assert ledger.fact('甲', 'M1').value == 5
        report = ledger.daily_report('2026-12-12')
        assert [(row.counter, row.value) for row in report] == [
            ('乙', 6), ('甲', 4),
        ]
        assert ledger.issue_daily('2026-12-12') == report

    def test_report_can_be_limited_to_counters(self, ledger):
        ledger.receive(main('A-M1', '甲', 'M1', 4))
        ledger.receive(main('B-M1', '乙', 'M1', 6))

        rows = ledger.issue_daily('2026-12-12', counters=['乙'])

        assert [row.counter for row in rows] == ['乙']


class test_persistence:

    def test_state_survives_reopening_the_ledger(self, tmp_path):
        path = tmp_path / 'ledger.sqlite'
        with Ledger(path) as ledger:
            ledger.receive(main('A-M1', '甲', 'M1', 4))
            ledger.receive(main('B-M1', '乙', 'M1', 6))
            ledger.issue_daily('2026-12-12')

        with Ledger(path) as reopened:
            assert reopened.fact('甲', 'M1').value == 4
            assert reopened.fact('乙', 'M1').value == 6
            assert [row.value for row in
                    reopened.daily_report('2026-12-12')] == [6, 4]


class test_envelope_validation:

    @pytest.mark.parametrize('kwargs', [
        {'kind': 'main'},
        {'kind': 'main', 'value': 1, 'delta': 1},
        {'kind': 'correction'},
        {'kind': 'correction', 'value': 1, 'delta': 1},
        {'kind': 'sideways', 'value': 1},
    ])
    def test_rejects_documents_that_cannot_be_settled(self, kwargs):
        with pytest.raises(EnvelopeError):
            Envelope('A-1', '甲', 'M1', **kwargs)

    @pytest.mark.parametrize('value', [True, 1.5, '4'])
    def test_rejects_non_integer_values(self, value):
        with pytest.raises(EnvelopeError):
            Envelope('A-1', '甲', 'M1', 'main', value=value)
