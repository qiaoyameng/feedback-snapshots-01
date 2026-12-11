from __future__ import annotations

from unittest.mock import patch

import pytest

from kombu.handover import (
    COVERED,
    DUPLICATE,
    RETRACTED,
    SETTLED,
    CoverageManifest,
    Delivery,
    HandoverLedger,
    HandoverReceiver,
    ManifestConflict,
    SignatureConflict,
    StaleManifest,
)


@pytest.fixture
def ledger(tmp_path):
    path = tmp_path / 'handover.sqlite'
    with HandoverLedger(path) as ledger:
        yield ledger


@pytest.fixture
def receiver(ledger):
    return HandoverReceiver(ledger)


class test_HandoverScenario:

    def test_both_routes_are_recorded_but_revision_settles_once(
            self, ledger, receiver):
        first = receiver.receive('new', 'new-3', '甲', 3, {'amount': 30})
        second = receiver.receive('old', 'old-3', '甲', 3, {'amount': 30})

        assert first.outcome is SETTLED
        assert second.outcome is DUPLICATE
        assert second.settlement == first.settlement

        assert [d.route for d in ledger.deliveries()] == ['new', 'old']
        assert [d.signature for d in ledger.deliveries()] == [
            'new-3', 'old-3']
        assert len(ledger.settlements()) == 1
        assert ledger.settlement('甲', 3).delivery_id == first.delivery.delivery_id

    def test_manifest_is_a_per_party_barrier_not_a_global_stop(
            self, ledger, receiver):
        receiver.receive('new', 'new-3', '甲', 3)
        receiver.receive('old', 'old-3', '甲', 3)

        ledger.apply_manifest(CoverageManifest(
            manifest_id='month-end', revision=1, covered={'甲': 3}))

        # already covered: 甲 v2 needs no business delivery
        old_two = receiver.receive('old', 'old-2', '甲', 2)
        assert old_two.outcome is COVERED
        assert old_two.settlement is None

        # 乙 is absent from the manifest, so v4 still has to arrive
        old_four = receiver.receive('old', 'old-4', '乙', 4, {'amount': 40})
        assert old_four.outcome is SETTLED
        assert ledger.selection('乙')['version'] == 4

    def test_old_route_is_not_disabled_by_coverage(self, ledger, receiver):
        ledger.apply_manifest(CoverageManifest(
            manifest_id='m1', revision=1, covered={'甲': 3}))
        assert receiver.open_routes() == ('old', 'new')

        received = receiver.receive('old', 'old-9', '丙', 9)
        assert received.outcome is SETTLED
        assert ledger.delivery('old', 'old-9') is not None

    def test_revision_above_the_covered_bound_is_delivered(
            self, ledger, receiver):
        ledger.apply_manifest(CoverageManifest(
            manifest_id='m1', revision=1, covered={'甲': 3}))
        received = receiver.receive('new', 'new-4', '甲', 4)
        assert received.outcome is SETTLED

    def test_later_revision_becomes_the_current_selection(
            self, ledger, receiver):
        receiver.receive('new', 'new-2', '甲', 2)
        ledger.apply_manifest(CoverageManifest(
            manifest_id='m1', revision=1, covered={'甲': 2}))
        receiver.receive('new', 'new-5', '甲', 5)

        assert ledger.selection('甲')['version'] == 5
        assert ledger.selection('甲')['signature'] == 'new-5'

    def test_out_of_order_old_revision_does_not_replace_newer(
            self, ledger, receiver):
        receiver.receive('new', 'new-3', '甲', 3)
        receiver.receive('old', 'old-2', '甲', 2)
        assert ledger.selection('甲')['version'] == 3

    def test_old_route_replay_after_manifest_reports_duplicate(
            self, ledger, receiver):
        # already settled before the barrier; the replay is a duplicate, not
        # a fresh "covered" item
        receiver.receive('new', 'new-3', '甲', 3)
        ledger.apply_manifest(CoverageManifest(
            manifest_id='m1', revision=1, covered={'甲': 3}))

        replay = receiver.receive('old', 'old-3', '甲', 3)
        assert replay.outcome is DUPLICATE
        assert replay.delivery.signature == 'old-3'
        assert len(ledger.settlements()) == 1

    def test_covered_item_never_settles(self, ledger, receiver):
        ledger.apply_manifest(CoverageManifest(
            manifest_id='m1', revision=1, covered={'甲': 3}))
        covered = receiver.receive('old', 'old-2', '甲', 2)
        assert covered.outcome is COVERED
        assert covered.settlement is None
        assert ledger.settlement('甲', 2) is None

    def test_retraction_wins_over_prior_settlement(self, ledger, receiver):
        receiver.receive('new', 'new-4', '乙', 4)
        ledger.apply_manifest(CoverageManifest(
            manifest_id='m2', revision=2, retracted={'乙': (4,)}))
        replay = receiver.receive('old', 'old-4', '乙', 4)
        assert replay.outcome is RETRACTED
        assert replay.settlement is None

    def test_ack_alone_never_withdraws_a_revision(self, ledger, receiver):
        received = receiver.receive('new', 'new-3', '乙', 4)
        assert received.outcome is SETTLED

        receiver.ack('new', 'new-3')

        assert ledger.selection('乙')['version'] == 4
        assert ledger.acknowledgements() == [{
            'route': 'new', 'signature': 'new-3',
            'acked_at': ledger.acknowledgements()[0]['acked_at'],
        }]
        assert ledger.current_result()['乙']['version'] == 4

    def test_explicit_manifest_retraction_removes_the_revision(
            self, ledger, receiver):
        receiver.receive('new', 'new-4', '乙', 4)
        assert ledger.selection('乙')['version'] == 4

        ledger.apply_manifest(CoverageManifest(
            manifest_id='m2', revision=2,
            covered={'甲': 3}, retracted={'乙': (4,)}))

        assert ledger.selection('乙') is None
        assert '乙' not in ledger.current_result()
        withdrawn = ledger.settlement('乙', 4)
        assert withdrawn is not None
        assert not withdrawn.active
        assert withdrawn.withdrawn_by == 'm2'

    def test_retracted_revision_is_not_delivered_again(
            self, ledger, receiver):
        ledger.apply_manifest(CoverageManifest(
            manifest_id='m2', revision=2, retracted={'乙': (4,)}))
        received = receiver.receive('old', 'old-4', '乙', 4)
        assert received.outcome is RETRACTED
        assert received.settlement is None
        assert ledger.settlement('乙', 4) is None
        # the route delivery is still visible for the confirmation account
        assert ledger.delivery('old', 'old-4') is not None

    def test_retraction_of_unknown_party_is_recorded(self, ledger, receiver):
        ledger.apply_manifest(CoverageManifest(
            manifest_id='m2', revision=2, retracted={'乙': (4,)}))
        assert ledger.is_retracted('乙', 4)
        assert not ledger.is_retracted('乙', 5)


class test_RestartAndReplay:

    def test_signatures_survive_a_reopen(self, tmp_path):
        path = tmp_path / 'handover.sqlite'
        with HandoverLedger(path) as ledger:
            receiver = HandoverReceiver(ledger)
            receiver.receive('new', 'new-3', '甲', 3, {'amount': 30})
            # crash before the old route's signature is registered

        with HandoverLedger(path) as ledger:
            assert ledger.delivery('new', 'new-3') is not None
            assert ledger.delivery('old', 'old-3') is None

            receiver = HandoverReceiver(ledger)
            replay = receiver.receive('old', 'old-3', '甲', 3, {'amount': 30})

            assert replay.outcome is DUPLICATE
            assert replay.settlement.delivery_id == 1
            assert ledger.delivery('old', 'old-3') is not None
            assert ledger.delivery('new', 'new-3') is not None
            assert len(ledger.settlements()) == 1

    def test_redelivered_signature_is_not_a_new_delivery(
            self, ledger, receiver):
        first = receiver.receive('old', 'old-3', '甲', 3)
        again = receiver.receive('old', 'old-3', '甲', 3)

        assert again.replayed is True
        assert again.delivery.delivery_id == first.delivery.delivery_id
        assert len(ledger.deliveries('old')) == 1
        assert len(ledger.positions('old')) == 1

    def test_signature_reuse_for_another_revision_is_rejected(
            self, ledger, receiver):
        receiver.receive('old', 'old-3', '甲', 3)
        with pytest.raises(SignatureConflict):
            receiver.receive('old', 'old-3', '乙', 4)

    def test_same_signature_on_two_routes_is_two_deliveries(
            self, ledger, receiver):
        left = receiver.receive('old', 'shared', '甲', 3)
        right = receiver.receive('new', 'shared', '甲', 3)
        assert left.delivery.delivery_id != right.delivery.delivery_id
        assert right.outcome is DUPLICATE


class test_Positions:

    def test_positions_chain_the_confirmed_range(self, ledger, receiver):
        receiver.receive('old', 'old-1', '甲', 1)
        receiver.receive('old', 'old-2', '甲', 2)
        receiver.receive('old', 'old-3', '甲', 3)
        ledger.apply_manifest(CoverageManifest(
            manifest_id='m1', revision=1, covered={'甲': 3}))
        receiver.receive('old', 'old-4', '乙', 4)

        positions = ledger.positions('old')
        assert [p.signature for p in positions] == [
            'old-1', 'old-2', 'old-3', 'old-4']
        assert positions[0].range_start is None
        assert positions[0].range_end == 'old-1'
        assert positions[3].range_start == 'old-3'
        assert positions[3].range_end == 'old-4'
        assert positions[3].party == '乙'
        assert positions[3].delivery_id == positions[3].delivery_id

    def test_position_points_back_to_the_actual_delivery(
            self, ledger, receiver):
        received = receiver.receive('new', 'new-3', '甲', 3)
        position = received.position
        delivery = ledger.delivery('new', 'new-3')
        assert isinstance(delivery, Delivery)
        assert position.delivery_id == delivery.delivery_id
        assert ledger.selection('甲')['delivery_id'] == delivery.delivery_id

    def test_position_is_not_duplicated_on_replay(self, ledger, receiver):
        first = receiver.receive('old', 'old-3', '甲', 3)
        second = receiver.receive('old', 'old-3', '甲', 3)
        assert second.position.position_id == first.position.position_id

    def test_can_skip_position_for_a_delivery(self, ledger, receiver):
        received = receiver.receive(
            'new', 'new-3', '甲', 3, confirm_position=False)
        assert received.position is None
        assert ledger.positions('new') == []

    def test_next_old_signature_is_queryable(self, ledger, receiver):
        receiver.receive('old', 'old-3', '甲', 3)
        receiver.receive('old', 'old-4', '乙', 4)
        assert receiver.next_old_after('old-3') == 'old-4'
        assert receiver.next_old_after('old-4') is None


class test_Manifests:

    def test_replaying_an_identical_manifest_is_a_noop(self, ledger):
        manifest = CoverageManifest('m1', 1, {'甲': 3})
        ledger.apply_manifest(manifest)
        ledger.apply_manifest(manifest)
        assert len(ledger.manifest_history()) == 1

    def test_reusing_a_revision_with_new_contents_is_rejected(self, ledger):
        ledger.apply_manifest(CoverageManifest('m1', 1, {'甲': 3}))
        with pytest.raises(ManifestConflict):
            ledger.apply_manifest(CoverageManifest('m1', 1, {'甲': 4}))

    def test_older_manifest_is_rejected(self, ledger):
        ledger.apply_manifest(CoverageManifest('m2', 2, {'甲': 3}))
        with pytest.raises(StaleManifest):
            ledger.apply_manifest(CoverageManifest('m1', 1, {'甲': 2}))

    def test_latest_manifest_wins(self, ledger):
        ledger.apply_manifest(CoverageManifest('m1', 1, {'甲': 3}))
        ledger.apply_manifest(CoverageManifest('m2', 2, {'甲': 4}))
        assert ledger.latest_manifest().revision == 2
        assert ledger.coverage_bound('甲') == 4

    def test_party_missing_from_manifest_has_no_bound(self, ledger):
        ledger.apply_manifest(CoverageManifest('m1', 1, {'甲': 3}))
        assert ledger.coverage_bound('乙') is None
        assert not ledger.covered('乙', 1)

    def test_manifest_requires_positive_revision(self, ledger):
        with pytest.raises(ValueError):
            ledger.apply_manifest(CoverageManifest('m0', 0, {'甲': 1}))

    def test_manifest_requires_an_id(self, ledger):
        with pytest.raises(ValueError):
            ledger.apply_manifest(CoverageManifest('', 1, {'甲': 1}))


class test_Statement:

    def test_statement_exposes_the_whole_confirmation_account(
            self, ledger, receiver):
        receiver.receive('new', 'new-3', '甲', 3, {'amount': 30})
        receiver.receive('old', 'old-3', '甲', 3, {'amount': 30})
        ledger.apply_manifest(CoverageManifest(
            'm1', 1, {'甲': 3}))
        receiver.receive('old', 'old-2', '甲', 2)
        receiver.receive('old', 'old-4', '乙', 4, {'amount': 40})
        receiver.ack('old', 'old-4')

        statement = ledger.statement()

        deliveries = {(d['route'], d['signature'])
                      for d in statement['route_deliveries']}
        assert deliveries == {
            ('new', 'new-3'),
            ('old', 'old-3'),
            ('old', 'old-2'),
            ('old', 'old-4'),
        }
        assert statement['intake'] == {'old': True, 'new': True}
        assert len(statement['business_settlements']) == 2
        assert statement['current_result']['甲']['version'] == 3
        assert statement['current_result']['乙']['version'] == 4
        assert statement['current_result']['乙']['signature'] == 'old-4'
        assert [p['signature'] for p in statement['checkpoints']['old']] == [
            'old-3', 'old-2', 'old-4']
        assert statement['checkpoints']['old'][2]['delivery_id'] == (
            statement['route_deliveries'][3]['delivery_id'])

    def test_statement_is_json_serializable(self, ledger, receiver):
        import json
        receiver.receive('new', 'new-3', '甲', 3, {'amount': 30})
        json.dumps(ledger.statement(), ensure_ascii=False)


class test_ConcurrentIntake:

    def test_both_ports_racing_settle_once(self, tmp_path):
        import threading

        path = tmp_path / 'handover.sqlite'
        HandoverLedger(path).close()
        ready = threading.Barrier(2)
        outcomes = []

        def consume(route, signature):
            ledger = HandoverLedger(path)
            try:
                receiver = HandoverReceiver(ledger)
                ready.wait(timeout=5)
                outcomes.append(
                    receiver.receive(route, signature, '甲', 3).outcome)
            finally:
                ledger.close()

        threads = [
            threading.Thread(target=consume, args=('old', 'old-3')),
            threading.Thread(target=consume, args=('new', 'new-3')),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        assert sorted(outcome.value for outcome in outcomes) == [
            'duplicate', 'settled']

        with HandoverLedger(path) as ledger:
            assert len(ledger.deliveries()) == 2
            assert len(ledger.settlements()) == 1


class test_LedgerTransactions:

    def test_settle_is_idempotent(self, ledger):
        with patch('kombu.handover.ledger._utcnow', return_value='t0'):
            delivery, _ = ledger.add_delivery('new', 'new-3', '甲', 3)
            first, created = ledger.settle('甲', 3, delivery.delivery_id)
        second, created_again = ledger.settle('甲', 3, delivery.delivery_id)
        assert created is True
        assert created_again is False
        assert second == first

    def test_withdraw_missing_settlement_is_a_noop(self, ledger):
        assert ledger.withdraw('乙', 4, 'm1') is False

    def test_withdraw_is_idempotent(self, ledger, receiver):
        receiver.receive('new', 'new-4', '乙', 4)
        assert ledger.withdraw('乙', 4, 'm1') is True
        assert ledger.withdraw('乙', 4, 'm2') is False
        assert ledger.settlement('乙', 4).withdrawn_by == 'm1'

    def test_selection_is_none_for_unknown_party(self, ledger):
        assert ledger.selection('甲') is None

    def test_deliveries_can_be_filtered_by_route(self, ledger, receiver):
        receiver.receive('new', 'new-3', '甲', 3)
        receiver.receive('old', 'old-3', '甲', 3)
        assert [d.signature for d in ledger.deliveries('new')] == ['new-3']
        assert [d.signature for d in ledger.deliveries('old')] == ['old-3']

    def test_unknown_route_is_rejected(self, ledger):
        with pytest.raises(ValueError):
            receiver = HandoverReceiver(ledger)
            receiver.receive('sidecar', 'x-1', '甲', 1)

    def test_iter_settlements(self, ledger, receiver):
        receiver.receive('new', 'new-3', '甲', 3)
        receiver.receive('old', 'old-4', '乙', 4)
        assert [s.party for s in ledger.iter_settlements()] == ['乙', '甲']
