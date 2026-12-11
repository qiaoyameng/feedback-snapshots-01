"""Shift-handover backlog tracking.

A handover board answers a question a raw broker view cannot: how many
*business* orders in a region are waiting to be picked up, in transit with a
consumer, or durably finished.  A naive backlog number lumps three very
different things together:

* messages still held by the broker and never handed to a consumer
  (``PENDING`` -- true waiting work),
* messages a consumer has prefetched but has not acknowledged yet
  (``IN_TRANSIT`` -- work already handed out), and
* messages that have been acknowledged and durably stored
  (``COMPLETED`` -- finished work that must never be counted as backlog).

This module keeps those states separate and, crucially, makes every
transition *idempotent on a single business identity*.  Re-delivering a
message therefore never moves a finished order back into the backlog:

* an unacked order whose consumer drops is restored by the broker and moves
  from ``IN_TRANSIT`` back to ``PENDING`` (the two counters never hold it at
  the same time),
* a re-delivery of an already completed order only records a transport
  retry receipt; the order stays ``COMPLETED`` and ``PENDING`` /
  ``IN_TRANSIT`` do not grow,
* two independent parcels that happen to share a display number (for
  example one per region) stay separate, because the identity is
  ``(region, parcel_id)`` rather than the display number,
* every state change keeps an append-only evidence entry, so after a restart
  the exact history of every parcel can be reconstructed.

The board is transport agnostic: it only needs to observe
:class:`~kombu.Message` objects moving through a Kombu channel.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Mapping, Optional, Tuple, Union

from .entity import Exchange, Queue
from .messaging import Consumer, Producer

if TYPE_CHECKING:  # pragma: no cover
    from kombu.connection import Connection
    from kombu.message import Message

__all__ = (
    'PENDING',
    'IN_TRANSIT',
    'COMPLETED',
    'STATES',
    'BusinessStates',
    'HandoverEvent',
    'HandoverBoard',
    'HandoverMonitor',
    'HandoverPage',
    'RegionRow',
    'MessageView',
)

#: Waiting to be picked up: the broker holds the message and no consumer has
#: been handed it yet.
PENDING = 'PENDING'

#: Handed to a consumer (prefetched / unacked) but not yet completed.
IN_TRANSIT = 'IN_TRANSIT'

#: Acknowledged and durably stored; no longer part of the backlog.
COMPLETED = 'COMPLETED'

STATES = frozenset({PENDING, IN_TRANSIT, COMPLETED})

#: Header/body keys consulted, in order, to identify a parcel.
_PARCEL_ID_KEYS = ('parcel_id', 'order_id', 'id')
_DISPLAY_NO_KEYS = ('display_no', 'display_number', 'order_no')
_REGION_KEYS = ('region', 'zone', 'area')


class BusinessStates:
    """Namespace holding the business lifecycle state constants."""

    PENDING = PENDING
    IN_TRANSIT = IN_TRANSIT
    COMPLETED = COMPLETED


@dataclass(frozen=True)
class HandoverEvent:
    """A single, immutable piece of evidence for a parcel transition.

    Attributes:
    -----------
        parcel_id: Stable business identity of the parcel.
        region: Region the parcel belongs to.
        from_state: State before the transition, or :const:`None` when the
            parcel is observed for the first time.
        to_state: State after the transition.
        delivery_tag: The Kombu delivery tag of the message that caused the
            event.  Combined with the ``redelivered`` flag it distinguishes a
            transport retry from a first delivery.
        attempt: Delivery attempt number for this parcel (1-based).
        redelivered: Whether the triggering message was a broker re-delivery.
        retry_receipt: Set when the event is only a transport retry for a
            parcel that is already :data:`COMPLETED`.
        detail: Human readable explanation of why nothing changed.
    """

    parcel_id: str
    region: str
    display_no: Optional[str]
    from_state: Optional[str]
    to_state: Optional[str]
    delivery_tag: Any
    attempt: int
    redelivered: bool = False
    retry_receipt: bool = False
    detail: str = ''

    def as_dict(self) -> Dict[str, Any]:
        return {
            'parcel_id': self.parcel_id,
            'region': self.region,
            'display_no': self.display_no,
            'from_state': self.from_state,
            'to_state': self.to_state,
            'delivery_tag': self.delivery_tag,
            'attempt': self.attempt,
            'redelivered': self.redelivered,
            'retry_receipt': self.retry_receipt,
            'detail': self.detail,
        }


@dataclass
class _Parcel:
    """Internal bookkeeping for one business parcel."""

    parcel_id: str
    region: str
    display_no: Optional[str]
    state: str
    active_tag: Any = None
    attempt: int = 0
    seen_tags: set = field(default_factory=set)
    retry_receipts: int = 0


class HandoverBoard:
    """Per-region backlog board driven by observed Kombu messages.

    The board is the single source of truth for business counts.  It is fed
    through three observation hooks that mirror the message lifecycle:

    * :meth:`on_publish` -- a new parcel enters the region and is waiting,
    * :meth:`on_deliver` -- a consumer has been handed the message,
    * :meth:`on_ack` -- the message was acknowledged and the parcel is
      durably complete.

    Re-deliveries are recognised from the Kombu ``redelivered`` flag and from
    fresh delivery tags.  They never resurrect a completed parcel into the
    backlog; instead :meth:`transport_retries` counts the retry receipts.

    Parameters:
    -----------
        region: Optional default region for messages that do not carry their
            own region marker.
    """

    def __init__(self, region: Optional[str] = None):
        self.default_region = region
        self._parcels: Dict[Tuple[str, str], _Parcel] = {}
        self._events: List[HandoverEvent] = []
        self._retry_receipts: Dict[Tuple[str, str], int] = {}

    # ------------------------------------------------------------------ #
    # observation hooks
    # ------------------------------------------------------------------ #
    def on_publish(self, message: Union['Message', Mapping[str, Any]]
                   ) -> HandoverEvent:
        """Record a newly published parcel as waiting to be picked up.

        ``message`` may be a Kombu :class:`~kombu.Message` or the plain
        payload mapping handed to the producer; either is enough to identify
        the business parcel before any delivery exists.
        """
        region, parcel_id, display_no = self._identity(message)
        key = (region, parcel_id)
        parcel = self._parcels.get(key)
        if parcel is None:
            parcel = _Parcel(parcel_id, region, display_no, PENDING)
            self._parcels[key] = parcel
            return self._record(
                parcel, None, PENDING, message,
                tag=self._optional_tag(message),
                detail='parcel published and waiting',
            )
        # Re-publishing the same business identity is not new work.
        return self._record(
            parcel, parcel.state, parcel.state, message,
            tag=self._optional_tag(message),
            detail='re-publish of known parcel ignored for backlog',
        )

    def on_deliver(self, message: 'Message') -> HandoverEvent:
        """Record that a consumer has been handed a message.

        A first delivery moves ``PENDING`` (or a previously unseen parcel)
        into ``IN_TRANSIT``.  A re-delivery after a consumer drop moves the
        parcel back to ``PENDING`` first is handled by the broker restore;
        here the redelivered message simply takes it ``IN_TRANSIT`` again.
        A re-delivery of a completed parcel is recorded as a transport retry
        only.
        """
        region, parcel_id, display_no = self._identity(message)
        key = (region, parcel_id)
        redelivered = self._is_redelivered(message)
        parcel = self._parcels.get(key)

        if parcel is None:
            parcel = _Parcel(parcel_id, region, display_no, PENDING)
            self._parcels[key] = parcel

        if parcel.state == COMPLETED:
            # Finished business never re-enters the backlog.
            parcel.retry_receipts += 1
            self._retry_receipts[key] = parcel.retry_receipts
            self._register_tag(parcel, message)
            return self._record(
                parcel, COMPLETED, COMPLETED, message,
                redelivered=redelivered, retry_receipt=True,
                detail='redelivery of completed parcel: retry receipt only',
            )

        from_state = parcel.state
        self._register_tag(parcel, message)
        if from_state != IN_TRANSIT:
            parcel.state = IN_TRANSIT
        return self._record(
            parcel, from_state, parcel.state, message,
            redelivered=redelivered,
            detail='message handed to consumer'
            if not redelivered else 'redelivered message handed to consumer',
        )

    def on_ack(self, message: 'Message') -> HandoverEvent:
        """Record the durable completion of a delivered parcel."""
        region, parcel_id, display_no = self._identity(message)
        key = (region, parcel_id)
        parcel = self._parcels.get(key)
        redelivered = self._is_redelivered(message)

        if parcel is None:
            parcel = _Parcel(parcel_id, region, display_no, IN_TRANSIT)
            self._parcels[key] = parcel
            self._register_tag(parcel, message)

        if parcel.state == COMPLETED:
            # Duplicate acknowledgement of an already stored parcel.
            return self._record(
                parcel, COMPLETED, COMPLETED, message,
                redelivered=redelivered,
                detail='duplicate ack ignored; parcel already completed',
            )

        from_state = parcel.state
        parcel.state = COMPLETED
        parcel.active_tag = None
        return self._record(
            parcel, from_state, COMPLETED, message,
            redelivered=redelivered, detail='parcel durably completed',
        )

    def on_consumer_lost(self, message: 'Message') -> HandoverEvent:
        """Record an in-transit parcel returning to the waiting pool.

        This mirrors the broker restoring an unacknowledged message (for
        example when a consumer disconnects).  The parcel leaves
        ``IN_TRANSIT`` and becomes ``PENDING`` atomically, so it is never
        counted in both buckets at once.
        """
        region, parcel_id, _ = self._identity(message)
        key = (region, parcel_id)
        parcel = self._parcels.get(key)
        if parcel is None:
            parcel = _Parcel(parcel_id, region, self._display_no(message),
                             PENDING)
            self._parcels[key] = parcel
            return self._record(parcel, None, PENDING, message,
                                detail='unknown parcel restored as waiting')

        if parcel.state == COMPLETED:
            parcel.retry_receipts += 1
            self._retry_receipts[key] = parcel.retry_receipts
            return self._record(
                parcel, COMPLETED, COMPLETED, message,
                redelivered=True, retry_receipt=True,
                detail='restore attempt for completed parcel ignored',
            )

        from_state = parcel.state
        parcel.state = PENDING
        parcel.active_tag = None
        return self._record(
            parcel, from_state, PENDING, message, redelivered=True,
            detail='consumer lost; unacked parcel returned to waiting',
        )

    # ------------------------------------------------------------------ #
    # read model
    # ------------------------------------------------------------------ #
    def counts(self, region: Optional[str] = None) -> Dict[str, int]:
        """Return ``pending`` / ``in_transit`` / ``completed`` counts.

        The three buckets are mutually exclusive, so their sum equals the
        number of distinct business parcels known to the region regardless
        of prefetch size or how often a message was re-delivered.
        """
        result = {PENDING: 0, IN_TRANSIT: 0, COMPLETED: 0}
        for parcel in self._parcels.values():
            if region is not None and parcel.region != region:
                continue
            result[parcel.state] += 1
        return {
            'pending': result[PENDING],
            'in_transit': result[IN_TRANSIT],
            'completed': result[COMPLETED],
        }

    def backlog(self, region: Optional[str] = None) -> int:
        """Return outstanding business work (waiting plus in transit).

        Completed parcels and transport retries are excluded.
        """
        counts = self.counts(region)
        return counts['pending'] + counts['in_transit']

    def state_of(self, region: str, parcel_id: str) -> Optional[str]:
        """Return the current business state of a parcel, if known."""
        parcel = self._parcels.get((region, parcel_id))
        return None if parcel is None else parcel.state

    def parcels(self, region: Optional[str] = None) -> List[Dict[str, Any]]:
        """Return a snapshot of every parcel and its evidence coordinates."""
        return [
            {
                'parcel_id': parcel.parcel_id,
                'region': parcel.region,
                'display_no': parcel.display_no,
                'state': parcel.state,
                'attempt': parcel.attempt,
                'retry_receipts': parcel.retry_receipts,
                'delivery_tag': parcel.active_tag,
            }
            for parcel in self._parcels.values()
            if region is None or parcel.region == region
        ]

    def transport_retries(self, region: Optional[str] = None) -> int:
        """Return the number of transport retry receipts for finished work.

        These retries are deliberately kept out of the business backlog.
        """
        return sum(
            receipts for (parcel_region, _), receipts
            in self._retry_receipts.items()
            if region is None or parcel_region == region
        )

    def evidence(self, region: Optional[str] = None,
                 parcel_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Return append-only evidence events, newest last.

        Filters may be combined.  This is the audit trail that lets every
        displayed state be traced back to a concrete delivery after restart.
        """
        return [
            event.as_dict()
            for event in self._events
            if (region is None or event.region == region)
            and (parcel_id is None or event.parcel_id == parcel_id)
        ]

    def snapshot(self) -> Dict[str, Any]:
        """Return a fully serialisable snapshot suitable for persistence."""
        return {
            'default_region': self.default_region,
            'parcels': [
                {
                    'parcel_id': parcel.parcel_id,
                    'region': parcel.region,
                    'display_no': parcel.display_no,
                    'state': parcel.state,
                    'active_tag': parcel.active_tag,
                    'attempt': parcel.attempt,
                    'seen_tags': sorted(parcel.seen_tags),
                    'retry_receipts': parcel.retry_receipts,
                }
                for parcel in self._parcels.values()
            ],
            'events': [event.as_dict() for event in self._events],
            'retry_receipts': [
                {'region': region, 'parcel_id': parcel_id, 'receipts': receipts}
                for (region, parcel_id), receipts
                in self._retry_receipts.items()
            ],
        }

    @classmethod
    def replay(cls, snapshot: Dict[str, Any]) -> 'HandoverBoard':
        """Rebuild a board from a :meth:`snapshot` after a restart.

        Both the parcel states and the full evidence trail are reconstructed,
        so every displayed count can still be traced to its originating
        deliveries.
        """
        board = cls(region=snapshot.get('default_region'))
        for record in snapshot.get('parcels', []):
            key = (record['region'], record['parcel_id'])
            board._parcels[key] = _Parcel(
                parcel_id=record['parcel_id'],
                region=record['region'],
                display_no=record.get('display_no'),
                state=record['state'],
                active_tag=record.get('active_tag'),
                attempt=record.get('attempt', 0),
                seen_tags=set(record.get('seen_tags', [])),
                retry_receipts=record.get('retry_receipts', 0),
            )
        for record in snapshot.get('retry_receipts', []):
            board._retry_receipts[
                (record['region'], record['parcel_id'])
            ] = record['receipts']
        board._events = [
            HandoverEvent(
                parcel_id=event['parcel_id'],
                region=event['region'],
                display_no=event.get('display_no'),
                from_state=event['from_state'],
                to_state=event['to_state'],
                delivery_tag=event['delivery_tag'],
                attempt=event['attempt'],
                redelivered=event.get('redelivered', False),
                retry_receipt=event.get('retry_receipt', False),
                detail=event.get('detail', ''),
            )
            for event in snapshot.get('events', [])
        ]
        return board

    # ------------------------------------------------------------------ #
    # internals
    # ------------------------------------------------------------------ #
    def _register_tag(self, parcel: _Parcel, message: 'Message') -> None:
        tag = self._tag(message)
        is_new_tag = tag not in parcel.seen_tags
        parcel.seen_tags.add(tag)
        if is_new_tag:
            parcel.attempt += 1
        parcel.active_tag = tag

    def _record(self, parcel: _Parcel, from_state: Optional[str],
                to_state: Optional[str],
                message: Union['Message', Mapping[str, Any]],
                redelivered: bool = False, retry_receipt: bool = False,
                detail: str = '', tag: Any = None) -> HandoverEvent:
        event = HandoverEvent(
            parcel_id=parcel.parcel_id,
            region=parcel.region,
            display_no=parcel.display_no,
            from_state=from_state,
            to_state=to_state,
            delivery_tag=tag if tag is not None else self._tag(message),
            attempt=parcel.attempt,
            redelivered=redelivered,
            retry_receipt=retry_receipt,
            detail=detail,
        )
        self._events.append(event)
        return event

    def _identity(
        self, message: Union['Message', Mapping[str, Any]],
    ) -> Tuple[str, str, Optional[str]]:
        data = self._payload(message)
        parcel_id = self._first(data, _PARCEL_ID_KEYS)
        if parcel_id is None:
            parcel_id = self._optional_tag(message)
        if parcel_id is None:
            raise ValueError('message carries no parcel identity')
        region = self._first(data, _REGION_KEYS) or self.default_region
        if region is None:
            raise ValueError(
                'message has no region and the board has no default region',
            )
        return str(region), str(parcel_id), self._display_no(message)

    def _display_no(self, message: Union['Message', Mapping[str, Any]]
                    ) -> Optional[str]:
        return self._first(self._payload(message), _DISPLAY_NO_KEYS)

    @staticmethod
    def _first(data: Mapping[str, Any], keys: Iterable[str]) -> Optional[str]:
        for key in keys:
            value = data.get(key)
            if value is not None:
                return value
        return None

    @staticmethod
    def _payload(message: Union['Message', Mapping[str, Any]]
                 ) -> Mapping[str, Any]:
        if isinstance(message, Mapping):
            return message
        data = getattr(message, 'payload', None)
        if isinstance(data, Mapping):
            return data
        body = getattr(message, 'body', None)
        if isinstance(body, Mapping):
            return body
        return {}

    @staticmethod
    def _optional_tag(message: Union['Message', Mapping[str, Any]]) -> Any:
        if isinstance(message, Mapping):
            return None
        return getattr(message, 'delivery_tag', None)

    @staticmethod
    def _is_redelivered(message: 'Message') -> bool:
        raw = getattr(message, '_raw', None)
        if isinstance(raw, Mapping) and raw.get('redelivered'):
            return True
        delivery_info = getattr(message, 'delivery_info', None) or {}
        return bool(delivery_info.get('redelivered'))

    @staticmethod
    def _tag(message: Union['Message', Mapping[str, Any]]) -> Any:
        return HandoverBoard._optional_tag(message)


@dataclass(frozen=True)
class RegionRow:
    """One region's row on the handover page."""

    region: str
    pending: int
    in_transit: int
    completed: int
    transport_retries: int

    @property
    def backlog(self) -> int:
        """Outstanding business work, excluding finished parcels."""
        return self.pending + self.in_transit

    @property
    def total(self) -> int:
        """Distinct business parcels in the region, independent of prefetch."""
        return self.pending + self.in_transit + self.completed

    def as_dict(self) -> Dict[str, Any]:
        return {
            'region': self.region,
            'pending': self.pending,
            'in_transit': self.in_transit,
            'completed': self.completed,
            'transport_retries': self.transport_retries,
            'backlog': self.backlog,
            'total': self.total,
        }


class HandoverPage:
    """Read model presented to the on-duty operator, grouped by region."""

    def __init__(self, board: 'HandoverBoard',
                 regions: Optional[Iterable[str]] = None):
        self.board = board
        self.regions = list(regions) if regions is not None else None

    def row(self, region: str) -> RegionRow:
        counts = self.board.counts(region)
        return RegionRow(
            region=region,
            pending=counts['pending'],
            in_transit=counts['in_transit'],
            completed=counts['completed'],
            transport_retries=self.board.transport_retries(region),
        )

    def rows(self) -> List[RegionRow]:
        regions = self.regions
        if regions is None:
            regions = sorted({
                parcel['region'] for parcel in self.board.parcels()
            })
        return [self.row(region) for region in regions]

    def as_dict(self) -> Dict[str, Any]:
        rows = self.rows()
        return {
            'regions': [row.as_dict() for row in rows],
            'totals': {
                'pending': sum(row.pending for row in rows),
                'in_transit': sum(row.in_transit for row in rows),
                'completed': sum(row.completed for row in rows),
                'transport_retries': sum(
                    row.transport_retries for row in rows
                ),
            },
        }


class MessageView:
    """Bundle of the three Kombu states the handover board must separate.

    The board's whole point is that these are different:

    * ``ready`` messages still sit in the broker queue and have never been
      handed to a consumer,
    * ``prefetched`` messages were handed out (the channel's QoS
      ``_delivered`` map) but are not yet acknowledged,
    * ``acknowledged`` messages were confirmed and removed from both views.

    A naive ``backlog = ready + prefetched + acknowledged`` conflates them;
    the :class:`HandoverBoard` instead maps each distinct business parcel to
    exactly one lifecycle state.
    """

    def __init__(self, channel: Any, queue: Union[str, 'Queue']):
        self.channel = channel
        self.queue = queue.name if isinstance(queue, Queue) else queue

    def ready(self) -> int:
        """Messages still held by the broker, never handed to a consumer."""
        return self.channel._size(self.queue)

    def prefetched(self) -> int:
        """Delivered to a consumer but not yet acknowledged (unacked)."""
        qos = getattr(self.channel, 'qos', None)
        if qos is None or qos._delivered is None:
            return 0
        qos._flush()
        return len(qos._delivered)

    def as_dict(self) -> Dict[str, Any]:
        return {
            'queue': self.queue,
            'ready': self.ready(),
            'prefetched': self.prefetched(),
        }


class HandoverMonitor:
    """Drive a :class:`HandoverBoard` from live Kombu traffic.

    One monitor owns one region's queue on a ``memory://`` (or any virtual)
    transport.  Publishing, delivering, acknowledging and losing consumers are
    observed and translated into business state transitions while the actual
    Kombu messages continue to flow normally.

    Parameters:
    -----------
        connection: A Kombu :class:`~kombu.Connection`.
        region: Region name; also used as the queue, exchange and routing
            key unless ``queue`` is given.
        queue: Optional explicit queue name.
        prefetch_count: Optional consumer prefetch window, used to prove the
            counts do not drift when the window changes.
        board: Optional pre-existing board (for example one replayed from a
            snapshot).  A fresh board is created when omitted.
    """

    def __init__(self, connection: 'Connection', region: str,
                 queue: Optional[str] = None,
                 prefetch_count: Optional[int] = None,
                 board: Optional['HandoverBoard'] = None):
        self.connection = connection
        self.region = region
        self.queue_name = queue or region
        self.channel = connection.channel()
        self.exchange = Exchange(
            f'handover.{self.region}', type='direct', durable=False,
        )
        self.queue = Queue(
            self.queue_name, self.exchange, self.queue_name,
            durable=False,
        )
        self.queue.declare(channel=self.channel)
        self.board = board or HandoverBoard(region=region)
        self.prefetch_count = prefetch_count
        self._consumer = None
        self._delivered: List['Message'] = []

    @property
    def producer(self) -> Producer:
        if getattr(self, '_producer', None) is None:
            self._producer = Producer(
                self.channel, self.exchange, routing_key=self.queue_name,
            )
        return self._producer

    def publish(self, body: Mapping[str, Any]) -> None:
        """Publish a parcel, tagging it with its region for identification."""
        payload = dict(body)
        payload.setdefault('region', self.region)
        self.board.on_publish(payload)
        self.producer.publish(payload, routing_key=self.queue_name)

    def _ensure_consumer(self) -> Consumer:
        if self._consumer is None:
            self._consumer = Consumer(
                self.channel, self.queue,
                callbacks=[self._on_message],
                prefetch_count=self.prefetch_count,
            )
            self._consumer.consume()
        return self._consumer

    def _on_message(self, body: Any, message: 'Message') -> None:
        self.board.on_deliver(message)
        self._delivered.append(message)

    def deliver(self, timeout: float = 0.2) -> Optional['Message']:
        """Hand the next waiting parcel to the consumer (prefetch)."""
        self._ensure_consumer()
        before = len(self._delivered)
        try:
            self.connection.drain_events(timeout=timeout)
        except Exception:
            if len(self._delivered) == before:
                return None
        return self._delivered[-1] if len(self._delivered) > before else None

    def deliver_many(self, timeout: float = 0.2) -> List['Message']:
        """Drain until the prefetch window fills or the queue drains."""
        self._ensure_consumer()
        delivered: List['Message'] = []
        while True:
            before = len(self._delivered)
            try:
                self.connection.drain_events(timeout=timeout)
            except Exception:
                break
            if len(self._delivered) == before:
                break
            delivered.append(self._delivered[-1])
        return delivered

    def complete(self, message: 'Message') -> None:
        """Acknowledge a delivered parcel as durably complete."""
        self.board.on_ack(message)
        message.ack()

    def consumer_lost(self, message: 'Message') -> None:
        """Simulate a dropped consumer: the unacked parcel goes back waiting.

        The broker restore and the board transition happen together, so the
        parcel is never present in both ``PENDING`` and ``IN_TRANSIT``.
        """
        self.board.on_consumer_lost(message)
        message.requeue()

    def restore_visible(self) -> None:
        """Requeue every currently prefetched, unacked parcel at once."""
        prefetched = [
            message for message in self._delivered
            if not message.acknowledged
        ]
        for message in prefetched:
            self.consumer_lost(message)
        self._delivered = []

    def redeliver_completed(self, message: 'Message') -> 'Message':
        """Force a broker-level redelivery of an already completed parcel.

        The redelivery gets its own delivery receipt (the virtual broker keeps
        the delivery tag and flips the ``redelivered`` flag) but must not
        re-open the finished business parcel.  Building the redelivered
        message from :meth:`~kombu.transport.virtual.Message.serializable`
        mirrors the channel's own ``_restore`` path while leaving the waiting
        queue and its ordering untouched.
        """
        raw = message.serializable()
        raw['redelivered'] = True
        redelivered = self.channel.Message(raw, channel=self.channel)
        self.channel.qos.append(redelivered, redelivered.delivery_tag)
        self.board.on_deliver(redelivered)
        return redelivered

    def message_view(self) -> MessageView:
        """Expose the raw ready/prefetched broker counts for this region."""
        return MessageView(self.channel, self.queue)

    def page(self) -> HandoverPage:
        return HandoverPage(self.board, regions=[self.region])

    def counts(self) -> Dict[str, int]:
        return self.board.counts(self.region)

    def backlog(self) -> int:
        return self.board.backlog(self.region)

    def transport_retries(self) -> int:
        return self.board.transport_retries(self.region)

    def close(self) -> None:
        if self._consumer is not None:
            try:
                self._consumer.cancel()
            except Exception:  # pragma: no cover - defensive
                pass
        self.channel.close()

    def __enter__(self) -> 'HandoverMonitor':
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
