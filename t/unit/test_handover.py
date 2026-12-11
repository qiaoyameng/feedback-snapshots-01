"""Tests for the shift-handover backlog board (:mod:`kombu.handover`).

The tests pin the business rule behind the handover page: the three broker
views (waiting, prefetched-but-unacked, acknowledged) must never be lumped
into one backlog number, and re-delivery must not resurrect finished work.
"""

from __future__ import annotations

import json
from itertools import count
from types import SimpleNamespace

import pytest

from kombu import Connection
from kombu.handover import (
    COMPLETED,
    IN_TRANSIT,
    PENDING,
    HandoverBoard,
    HandoverMonitor,
    HandoverPage,
    MessageView,
)


def make_message(parcel_id, region, delivery_tag, *, display_no=None,
                 redelivered=False):
    """Build a minimal message object the board can observe."""
    payload = {'parcel_id': parcel_id, 'region': region}
    if display_no is not None:
        payload['display_no'] = display_no
    return SimpleNamespace(
        payload=payload,
        body=payload,
        delivery_tag=delivery_tag,
        delivery_info={'redelivered': redelivered} if redelivered else {},
        _raw={'redelivered': True} if redelivered else {},
    )


class test_HandoverBoard:

    def setup_method(self):
        self.board = HandoverBoard()

    def test_publish_deliver_ack_walks_the_three_states(self):
        message = make_message('A', 'north', 'tag-1')
        self.board.on_publish(message.payload)

        assert self.board.state_of('north', 'A') == PENDING
        assert self.board.counts('north') == {
            'pending': 1, 'in_transit': 0, 'completed': 0,
        }

        self.board.on_deliver(message)
        assert self.board.state_of('north', 'A') == IN_TRANSIT
        assert self.board.counts('north') == {
            'pending': 0, 'in_transit': 1, 'completed': 0,
        }

        self.board.on_ack(message)
        assert self.board.state_of('north', 'A') == COMPLETED
        assert self.board.counts('north') == {
            'pending': 0, 'in_transit': 0, 'completed': 1,
        }
        # Finished work is not backlog.
        assert self.board.backlog('north') == 0

    def test_states_are_mutually_exclusive_at_all_times(self):
        for parcel_id in 'ABCD':
            self.board.on_publish(
                {'parcel_id': parcel_id, 'region': 'north'},
            )
        delivered = []
        for index, parcel_id in enumerate('ABCD'):
            message = make_message(parcel_id, 'north', f'tag-{parcel_id}')
            self.board.on_deliver(message)
            delivered.append(message)
            counts = self.board.counts('north')
            # No parcel is ever in two buckets, so the total never drifts.
            assert sum(counts.values()) == 4

        self.board.on_ack(delivered[3])
        counts = self.board.counts('north')
        assert counts == {
            'pending': 0, 'in_transit': 3, 'completed': 1,
        }
        assert sum(counts.values()) == 4
        assert self.board.backlog('north') == 3

    def test_consumer_lost_moves_in_transit_back_to_pending_atomically(self):
        self.board.on_publish({'parcel_id': 'C', 'region': 'north'})
        message = make_message('C', 'north', 'tag-C')
        self.board.on_deliver(message)
        assert self.board.counts('north') == {
            'pending': 0, 'in_transit': 1, 'completed': 0,
        }

        event = self.board.on_consumer_lost(message)
        assert event.from_state == IN_TRANSIT
        assert event.to_state == PENDING
        # Waiting rises, in-transit falls, the parcel is never double counted.
        assert self.board.counts('north') == {
            'pending': 1, 'in_transit': 0, 'completed': 0,
        }

        # Re-delivery hands it out again without inflating the totals.
        redelivered = make_message(
            'C', 'north', 'tag-C', redelivered=True,
        )
        self.board.on_deliver(redelivered)
        assert self.board.counts('north') == {
            'pending': 0, 'in_transit': 1, 'completed': 0,
        }

    def test_redelivery_of_completed_parcel_is_retry_only(self):
        message = make_message('D', 'north', 'tag-D', display_no='D-100')
        self.board.on_publish(message.payload)
        self.board.on_deliver(message)
        self.board.on_ack(message)
        assert self.board.transport_retries('north') == 0

        redelivered = make_message(
            'D', 'north', 'tag-D-2', display_no='D-100', redelivered=True,
        )
        event = self.board.on_deliver(redelivered)

        assert event.retry_receipt is True
        assert self.board.state_of('north', 'D') == COMPLETED
        # Neither backlog bucket grows; completed stays exactly one.
        assert self.board.counts('north') == {
            'pending': 0, 'in_transit': 0, 'completed': 1,
        }
        assert self.board.backlog('north') == 0
        assert self.board.transport_retries('north') == 1

    def test_duplicate_ack_does_not_change_completed_count(self):
        message = make_message('D', 'north', 'tag-D')
        self.board.on_publish(message.payload)
        self.board.on_deliver(message)
        self.board.on_ack(message)
        event = self.board.on_ack(message)

        assert event.from_state == COMPLETED
        assert event.to_state == COMPLETED
        assert self.board.counts('north')['completed'] == 1

    def test_same_display_number_in_two_regions_stays_separate(self):
        north = make_message('D', 'north', 'tag-n', display_no='X-1')
        south = make_message('S1', 'south', 'tag-s', display_no='X-1')

        self.board.on_publish(north.payload)
        self.board.on_deliver(north)
        self.board.on_ack(north)

        self.board.on_publish(south.payload)
        self.board.on_deliver(south)

        assert self.board.counts('north') == {
            'pending': 0, 'in_transit': 0, 'completed': 1,
        }
        assert self.board.counts('south') == {
            'pending': 0, 'in_transit': 1, 'completed': 0,
        }
        # Identity is (region, parcel_id), never the display number.
        assert self.board.state_of('north', 'D') == COMPLETED
        assert self.board.state_of('south', 'S1') == IN_TRANSIT
        assert self.board.state_of('south', 'D') is None

    def test_republish_known_identity_is_not_new_work(self):
        self.board.on_publish({'parcel_id': 'A', 'region': 'north'})
        self.board.on_publish({'parcel_id': 'A', 'region': 'north'})
        assert self.board.counts('north')['pending'] == 1

    def test_evidence_is_append_only_and_replay_reconstructs_everything(self):
        message = make_message('C', 'north', 'tag-C')
        self.board.on_publish(message.payload)
        self.board.on_deliver(message)
        self.board.on_consumer_lost(message)
        redelivered = make_message('C', 'north', 'tag-C', redelivered=True)
        self.board.on_deliver(redelivered)
        self.board.on_ack(redelivered)

        snapshot = json.loads(json.dumps(self.board.snapshot()))
        restored = HandoverBoard.replay(snapshot)

        assert restored.counts('north') == self.board.counts('north')
        assert restored.evidence('north', 'C') == self.board.evidence(
            'north', 'C',
        )
        # Every state the parcel went through has a concrete evidence entry.
        transitions = {
            (event['from_state'], event['to_state'])
            for event in restored.evidence('north', 'C')
        }
        assert (None, PENDING) in transitions
        assert (PENDING, IN_TRANSIT) in transitions
        assert (IN_TRANSIT, PENDING) in transitions
        assert (IN_TRANSIT, COMPLETED) in transitions

    def test_requires_identity_or_region(self):
        with pytest.raises(ValueError):
            self.board.on_publish({'no_id': True})
        board = HandoverBoard(region='north')
        # The default region fills in when the payload omits one.
        board.on_publish({'parcel_id': 'A'})
        assert board.state_of('north', 'A') == PENDING

    def test_unannounced_delivery_and_ack_are_still_tracked(self):
        # A parcel observed only when it is handed over is still accounted
        # for exactly once, even without an explicit publish event.
        delivered = make_message('X', 'north', 'tag-x')
        event = self.board.on_deliver(delivered)
        assert event.from_state == PENDING
        assert self.board.state_of('north', 'X') == IN_TRANSIT

        other = make_message('Y', 'north', 'tag-y')
        self.board.on_ack(other)
        assert self.board.state_of('north', 'Y') == COMPLETED
        assert self.board.counts('north') == {
            'pending': 0, 'in_transit': 1, 'completed': 1,
        }

    def test_page_without_region_list_discovers_regions(self):
        self.board.on_publish({'parcel_id': 'A', 'region': 'north'})
        self.board.on_publish({'parcel_id': 'S1', 'region': 'south'})
        page = HandoverPage(self.board)
        assert {row.region for row in page.rows()} == {'north', 'south'}

    def test_restore_visible_returns_all_prefetched_to_waiting(self):
        region, = new_regions('north')
        connection = Connection(transport='memory')
        monitor = HandoverMonitor(
            connection, region, board=HandoverBoard(), prefetch_count=3,
        )
        try:
            for parcel_id in 'ABC':
                monitor.publish({'parcel_id': parcel_id})
            monitor.deliver_many()
            assert monitor.counts()['in_transit'] == 3
            monitor.restore_visible()
            assert monitor.counts() == {
                'pending': 3, 'in_transit': 0, 'completed': 0,
            }
            assert monitor.message_view().as_dict()['ready'] == 3
        finally:
            monitor.close()


unique = count()


def new_regions(*names):
    suffix = next(unique)
    return [f'{name}-{suffix}' for name in names]


class test_HandoverMonitorScenario:
    """End-to-end behaviour on the real ``memory://`` transport."""

    def setup_method(self):
        self.connection = Connection(transport='memory')
        self.board = HandoverBoard()

    def teardown_method(self):
        # The memory transport shares its queue dict across channels, so only
        # close after every assertion for the test has run.
        self.connection.close()

    def monitor(self, region, **kwargs):
        return HandoverMonitor(
            self.connection, region, board=self.board, **kwargs,
        )

    def test_full_shift_scenario(self):
        north_name, south_name = new_regions('north', 'south')
        north = self.monitor(north_name, prefetch_count=2)
        south = self.monitor(south_name)

        # North region: four independent business parcels A, B, C, D.
        for parcel_id in 'ABCD':
            north.publish({
                'parcel_id': parcel_id,
                'display_no': f'N-{parcel_id}',
            })
        # South receives an independent parcel carrying D's display number.
        south.publish({'parcel_id': 'S1', 'display_no': 'N-D'})

        assert north.counts() == {
            'pending': 4, 'in_transit': 0, 'completed': 0,
        }
        assert south.counts() == {
            'pending': 1, 'in_transit': 0, 'completed': 0,
        }

        # Prefetch A and B: they move to in-transit, C and D stay waiting.
        a = north.deliver()
        b = north.deliver()
        assert a.payload['parcel_id'] == 'A'
        assert b.payload['parcel_id'] == 'B'
        assert north.counts() == {
            'pending': 2, 'in_transit': 2, 'completed': 0,
        }
        # The prefetch window is full: no third parcel can be handed out.
        assert north.deliver() is None
        assert north.counts()['in_transit'] == 2

        # A and B drop with their consumer and return to the waiting pool.
        north.consumer_lost(a)
        north.consumer_lost(b)
        assert north.counts() == {
            'pending': 4, 'in_transit': 0, 'completed': 0,
        }

        # Reach the target handover state: A, B waiting; C in transit; D done.
        c = north.deliver()
        d = north.deliver()
        assert c.payload['parcel_id'] == 'C'
        assert d.payload['parcel_id'] == 'D'
        north.complete(d)

        assert north.counts() == {
            'pending': 2, 'in_transit': 1, 'completed': 1,
        }
        assert north.board.state_of(north_name, 'C') == IN_TRANSIT
        assert north.board.state_of(north_name, 'D') == COMPLETED
        assert north.backlog() == 3

        # The page groups real counts per region and keeps them separate.
        page = HandoverPage(self.board, regions=[north_name, south_name])
        rows = {row.region: row for row in page.rows()}
        assert rows[north_name].pending == 2
        assert rows[north_name].in_transit == 1
        assert rows[north_name].completed == 1
        assert rows[south_name].pending == 1
        page_dict = page.as_dict()
        assert {row['region'] for row in page_dict['regions']} == {
            north_name, south_name,
        }
        assert page_dict['totals'] == {
            'pending': 3, 'in_transit': 1, 'completed': 1,
            'transport_retries': 0,
        }
        # The display-number collision did not merge the two parcels.
        assert self.board.state_of(south_name, 'S1') == PENDING
        assert self.board.state_of(south_name, 'D') is None

        # C drops with its consumer: waiting rises, transit falls, done fixed.
        north.consumer_lost(c)
        assert north.counts() == {
            'pending': 3, 'in_transit': 0, 'completed': 1,
        }
        # And it is never held by both buckets at once.
        assert sum(north.counts().values()) == 4

        # Re-deliver C: it goes back in transit without changing the total.
        c_again = north.deliver()
        assert c_again is not None
        assert north.counts() == {
            'pending': 2, 'in_transit': 1, 'completed': 1,
        }

        # D's broker-level redelivery gets its own receipt but stays done.
        before = north.counts()
        redelivered_d = north.redeliver_completed(d)
        assert redelivered_d._raw.get('redelivered') is True
        assert north.counts() == before
        assert north.counts()['completed'] == 1
        assert north.transport_retries() == 1
        retry_events = [
            event for event in self.board.evidence(north_name, 'D')
            if event['retry_receipt']
        ]
        assert len(retry_events) == 1

        # South completes its own parcel independently of north's D.
        south_message = south.deliver()
        south.complete(south_message)
        assert south.counts() == {
            'pending': 0, 'in_transit': 0, 'completed': 1,
        }
        assert north.counts()['completed'] == 1

    def test_prefetch_size_does_not_drift_region_totals(self):
        region, = new_regions('north')
        results = {}
        for prefetch in (1, 2, 10):
            board = HandoverBoard()
            monitor = HandoverMonitor(
                self.connection, f'{region}-p{prefetch}',
                queue=f'{region}-p{prefetch}', board=board,
                prefetch_count=prefetch,
            )
            for parcel_id in 'ABCD':
                monitor.publish({'parcel_id': parcel_id})
            monitor.deliver_many()
            mid_flight = dict(monitor.counts())
            for message in list(monitor._delivered):
                monitor.complete(message)
            # Drain and finish anything the smaller windows had held back.
            while True:
                message = monitor.deliver()
                if message is None:
                    break
                monitor.complete(message)
            results[prefetch] = (mid_flight, monitor.counts())

        for prefetch, (mid_flight, final) in results.items():
            # Distinct parcels always sum to four, mid-flight or finished.
            assert sum(mid_flight.values()) == 4
            assert final == {
                'pending': 0, 'in_transit': 0, 'completed': 4,
            }

    def test_ready_prefetched_acknowledged_are_distinct_broker_views(self):
        region, = new_regions('north')
        monitor = self.monitor(region, prefetch_count=1)
        for parcel_id in 'AB':
            monitor.publish({'parcel_id': parcel_id})

        view = monitor.message_view()
        assert isinstance(view, MessageView)
        assert view.ready() == 2
        assert view.prefetched() == 0

        delivered = monitor.deliver()
        assert delivered is not None
        assert view.ready() == 1
        assert view.prefetched() == 1

        monitor.complete(delivered)
        # An acknowledged message leaves both the queue and the unacked map.
        assert view.ready() == 1
        assert view.prefetched() == 0

    def test_restart_replays_evidence_and_keeps_counts(self):
        north_name, = new_regions('north')
        north = self.monitor(north_name)
        for parcel_id in 'ABCD':
            north.publish({'parcel_id': parcel_id})
        first = north.deliver()
        second = north.deliver()
        north.complete(first)
        north.consumer_lost(second)

        snapshot = json.loads(json.dumps(self.board.snapshot()))
        replayed = HandoverBoard.replay(snapshot)

        assert replayed.counts(north_name) == self.board.counts(north_name)
        for parcel_id in 'ABCD':
            evidence = replayed.evidence(north_name, parcel_id)
            assert evidence, f'parcel {parcel_id} lost its evidence'
        # Replayed board continues to treat a finished redelivery as retry.
        d_message = make_message('A', north_name, 'retry', redelivered=True)
        replayed.on_deliver(d_message)
        assert replayed.state_of(north_name, 'A') == COMPLETED
        assert replayed.transport_retries(north_name) == 1
