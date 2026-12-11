"""Settlement example with Decimal-safe Kombu JSON delivery.

The example deliberately keeps three facts apart for every ticket:

* the value as it arrived after Kombu decoding (``Decimal`` or ``str``),
* the scale declared by the issuer, and
* the representation on the wire (Kombu's Decimal envelope or plain text).

A text receipt containing ``"0.005"`` is not proof that the original
declaration was ``Decimal("0.005")``.  It is reported as text and keeps its
own declaration.

Group settlement adds the original ticket values first and rounds the group
total once to whole cents.  Two independent half-cent tickets therefore book
``0.01`` rather than ``0.02``.  Original values remain available for audit.

The module has no dependency on a live broker: the memory transport is a real
Kombu transport, and the same JSON decoder is used for live messages and for
archived wire bodies.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterable, Mapping

from kombu import Connection, Consumer, Exchange, Queue
from kombu.message import Message
from kombu.utils.json import loads as kombu_json_loads

CENT = Decimal('0.01')
DIMENSIONS = ('payment-batch', 'shift')
_MISSING = object()


class ObservationError(ValueError):
    """Raised when a delivery is not a readable settlement message."""


@dataclass(frozen=True)
class Observation:
    """One ticket after Kombu decoding, with its wire-level provenance."""

    event_id: str
    ticket_id: str
    issue_id: str | None
    amount: Decimal | None
    amount_type: str
    value_scale: int | None
    declared_scale: int | None
    declared_scale_present: bool
    declared_format: str | None
    declared_format_present: bool
    original_representation: str
    original_scale: int | None
    allocations: tuple[tuple[str, str], ...]
    content_type: str
    wire_value: str | None
    problem: str | None = None


@dataclass(frozen=True)
class SettledTicket:
    """A ticket accepted into the book; its original value is not rounded."""

    event_id: str
    ticket_id: str
    issue_id: str | None
    amount: Decimal
    amount_type: str
    value_scale: int
    declared_scale: int
    declared_format: str | None
    original_representation: str
    allocations: tuple[tuple[str, str], ...]

    @property
    def original_text(self) -> str:
        # ``str`` preserves the exponent and the sign of a signed zero.
        return str(self.amount)


@dataclass(frozen=True)
class Quarantine:
    event_id: str
    ticket_id: str
    issue_id: str | None
    reason: str
    amount_type: str
    declared_scale: int | None
    declared_format: str | None
    original_representation: str


@dataclass(frozen=True)
class GroupTotal:
    dimension: str
    group: str
    original_total: Decimal
    booked_total: Decimal
    ticket_ids: tuple[str, ...]

    @property
    def ticket_count(self) -> int:
        return len(self.ticket_ids)


def _raw_json(raw: str | bytes | bytearray | memoryview) -> Any:
    if isinstance(raw, memoryview):
        raw = raw.tobytes()
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode('utf-8')
    return json.loads(raw)


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def _is_decimal_envelope(value: Any) -> bool:
    return (
        isinstance(value, dict) and
        value.keys() == {'__type__', '__value__'} and
        value['__type__'] == 'decimal'
    )


def _raw_representation(value: Any) -> str:
    if _is_decimal_envelope(value):
        return 'decimal'
    if isinstance(value, str):
        return 'text'
    return type(value).__name__


def _decimal_value(value: Any) -> tuple[Decimal | None, int | None]:
    if value is None:
        return None, None
    if isinstance(value, Decimal):
        decimal = value
    elif isinstance(value, str):
        try:
            decimal = Decimal(value)
        except InvalidOperation:
            return None, None
    else:
        return None, None
    if not decimal.is_finite():
        return None, None
    return decimal, -decimal.as_tuple().exponent


def _allocations(body: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    raw = body.get('allocations', _MISSING)
    if raw is _MISSING:
        raw = {
            dimension: body.get(dimension.replace('-', '_'))
            for dimension in DIMENSIONS
            if body.get(dimension.replace('-', '_')) is not None
        }
    if not isinstance(raw, Mapping):
        return ()
    return tuple(
        (dimension, str(raw[dimension]))
        for dimension in DIMENSIONS
        if raw.get(dimension) is not None
    )


def _validate(
    *,
    event_id: str,
    ticket_id: str,
    amount: Decimal | None,
    amount_scale: int | None,
    declared_scale: int | None,
    declared_scale_present: bool,
    declared_format: str | None,
    declared_format_present: bool,
    original: Decimal | None,
    amount_type: str,
    original_representation: str,
    wire_representation: str,
    allocations: tuple[tuple[str, str], ...],
) -> str | None:
    if not event_id:
        return 'event id is missing'
    if not ticket_id:
        return 'ticket id is missing'
    if amount is None:
        return 'amount is not a finite decimal'
    if not declared_scale_present:
        return 'issued decimal scale is missing'
    if declared_scale != amount_scale:
        return (
            f'declared scale {declared_scale!r} does not match '
            f'observed scale {amount_scale!r}'
        )
    if declared_format_present and declared_format != wire_representation:
        return (
            f'declared format {declared_format!r} does not match '
            f'wire representation {wire_representation!r}'
        )
    if original is None:
        return 'original value is missing or invalid'
    if original != amount:
        return 'original value differs from the settled amount'
    if original_representation != wire_representation:
        return 'original and amount use different wire representations'
    if wire_representation == 'decimal' and amount_type != 'Decimal':
        return 'decimal declaration decoded as text'
    if wire_representation == 'text' and amount_type != 'str':
        return 'text declaration decoded as Decimal'
    if not allocations:
        return 'no allocation group was declared'
    if any(not group for _, group in allocations):
        return 'allocation group is empty'
    return None


def _observation(decoded: Any, raw: Any, content_type: str) -> Observation:
    if not isinstance(decoded, dict) or not isinstance(raw, dict):
        raise ObservationError('settlement message must be a JSON object')

    event_id = str(decoded.get('event_id', ''))
    ticket_id = str(decoded.get('ticket_id', ''))
    amount = decoded.get('amount')
    amount_decimal, amount_scale = _decimal_value(amount)
    original = decoded.get('original_value', amount)
    original_decimal, original_scale = _decimal_value(original)

    declared_value = decoded.get(
        'declared_scale',
        decoded.get('decimal_scale', _MISSING),
    )
    declared_present = declared_value is not _MISSING
    try:
        declared = int(declared_value) if declared_present else None
    except (TypeError, ValueError):
        declared = None

    amount_raw = raw.get('amount')
    original_raw = raw.get('original_value', amount_raw)
    wire_representation = _raw_representation(amount_raw)
    original_representation = _raw_representation(original_raw)
    declared_format_value = decoded.get('declared_format', _MISSING)
    declared_format_present = declared_format_value is not _MISSING
    declared_format = (
        str(declared_format_value) if declared_format_present else None
    )
    amount_type = type(amount).__name__
    allocations = _allocations(decoded)
    problem = _validate(
        event_id=event_id,
        ticket_id=ticket_id,
        amount=amount_decimal,
        amount_scale=amount_scale,
        declared_scale=declared,
        declared_scale_present=declared_present,
        declared_format=declared_format,
        declared_format_present=declared_format_present,
        original=original_decimal,
        amount_type=amount_type,
        original_representation=original_representation,
        wire_representation=wire_representation,
        allocations=allocations,
    )
    return Observation(
        event_id=event_id,
        ticket_id=ticket_id,
        issue_id=(
            str(decoded['issue_id']) if decoded.get('issue_id') is not None
            else None
        ),
        amount=amount_decimal,
        amount_type=amount_type,
        value_scale=amount_scale,
        declared_scale=declared,
        declared_scale_present=declared_present,
        declared_format=declared_format,
        declared_format_present=declared_format_present,
        original_representation=original_representation,
        original_scale=original_scale,
        allocations=allocations,
        content_type=content_type,
        wire_value=(
            json.dumps(amount_raw, separators=(',', ':'), ensure_ascii=False)
            if amount_raw is not None else None
        ),
        problem=problem,
    )


def observations_from_message(message: Message) -> list[Observation]:
    """Read a live Kombu message, preserving its wire representation."""
    if message.content_type != 'application/json':
        raise ObservationError(
            f'unsupported content type {message.content_type!r}'
        )
    decoded_items = _as_list(message.decode())
    raw_items = _as_list(_raw_json(message.body))
    if len(decoded_items) != len(raw_items):
        raise ObservationError('decoded and raw message lengths differ')
    return [
        _observation(decoded, raw, message.content_type)
        for decoded, raw in zip(decoded_items, raw_items)
    ]


def archive_message(message: Message) -> dict[str, Any]:
    """Serialize one consumed message into an on-disk archive record."""
    body = message.body
    body_encoding = 'utf-8'
    if isinstance(body, memoryview):
        body = body.tobytes()
    if isinstance(body, (bytes, bytearray)):
        try:
            body = bytes(body).decode('utf-8')
        except UnicodeDecodeError:
            body = base64.b64encode(bytes(body)).decode('ascii')
            body_encoding = 'base64'
    return {
        'body': body,
        'body_encoding': body_encoding,
        'content_type': message.content_type,
        'content_encoding': message.content_encoding,
        'headers': dict(message.headers or {}),
    }


def archived_body(item: Mapping[str, Any]) -> str:
    body = item['body']
    if item.get('body_encoding') == 'base64':
        return base64.b64decode(body).decode('utf-8')
    return body


def message_from_archive(item: Mapping[str, Any]) -> Message:
    """Rebuild a Kombu message from an archive record."""
    return Message(
        body=archived_body(item),
        content_type=item.get('content_type', 'application/json'),
        content_encoding=item.get('content_encoding', 'utf-8'),
        headers=dict(item.get('headers') or {}),
    )


def observations_from_archive(item: Mapping[str, Any]) -> list[Observation]:
    """Read an archive record directly through Kombu's JSON decoder."""
    body = archived_body(item)
    content_type = item.get('content_type', 'application/json')
    if content_type != 'application/json':
        raise ObservationError(f'unsupported content type {content_type!r}')
    decoded_items = _as_list(kombu_json_loads(body))
    raw_items = _as_list(json.loads(body))
    if len(decoded_items) != len(raw_items):
        raise ObservationError('decoded and raw archive lengths differ')
    return [
        _observation(decoded, raw, content_type)
        for decoded, raw in zip(decoded_items, raw_items)
    ]


def read_both_ways(
    item: Mapping[str, Any],
) -> tuple[list[Observation], list[Observation]]:
    """Read one archive through both supported decoding paths."""
    return (
        observations_from_message(message_from_archive(item)),
        observations_from_archive(item),
    )


class SettlementBook:
    """Replay-safe booking with overlapping payment-batch and shift groups."""

    def __init__(self) -> None:
        self.tickets: dict[str, SettledTicket] = {}
        self.quarantine: list[Quarantine] = []
        self._event_ids: set[str] = set()
        self._ticket_ids: set[str] = set()
        self._issue_ids: set[str] = set()

    def settle(self, observation: Observation) -> bool:
        """Apply one observation once; return whether it was newly settled."""
        if observation.event_id in self._event_ids:
            return False
        self._event_ids.add(observation.event_id)

        identity = observation.issue_id
        if (
            observation.ticket_id in self._ticket_ids or
            (identity is not None and identity in self._issue_ids)
        ):
            # A resend may reword the literal scale, but the original issue
            # id keeps the first settled value and precision authoritative.
            return False

        if observation.problem is not None:
            self._quarantine(observation, observation.problem)
            return False
        if (
            observation.amount is None or
            observation.value_scale is None or
            observation.declared_scale is None
        ):
            self._quarantine(observation, 'booked value is incomplete')
            return False

        ticket = SettledTicket(
            event_id=observation.event_id,
            ticket_id=observation.ticket_id,
            issue_id=observation.issue_id,
            amount=observation.amount,
            amount_type=observation.amount_type,
            value_scale=observation.value_scale,
            declared_scale=observation.declared_scale,
            declared_format=observation.declared_format,
            original_representation=observation.original_representation,
            allocations=observation.allocations,
        )
        self.tickets[observation.ticket_id] = ticket
        self._ticket_ids.add(observation.ticket_id)
        if observation.issue_id is not None:
            self._issue_ids.add(observation.issue_id)
        return True

    def _quarantine(self, observation: Observation, reason: str) -> None:
        self.quarantine.append(Quarantine(
            event_id=observation.event_id,
            ticket_id=observation.ticket_id,
            issue_id=observation.issue_id,
            reason=reason,
            amount_type=observation.amount_type,
            declared_scale=observation.declared_scale,
            declared_format=observation.declared_format,
            original_representation=observation.original_representation,
        ))

    def settle_many(self, observations: Iterable[Observation]) -> int:
        return sum(self.settle(observation) for observation in observations)

    def _tickets_for(self, dimension: str, group: str):
        for ticket in self.tickets.values():
            if (dimension, group) in ticket.allocations:
                yield ticket

    def group_total(self, dimension: str, group: str) -> GroupTotal:
        tickets = list(self._tickets_for(dimension, group))
        original = sum((ticket.amount for ticket in tickets), Decimal('0'))
        return GroupTotal(
            dimension=dimension,
            group=group,
            original_total=original,
            booked_total=original.quantize(CENT, rounding=ROUND_HALF_UP),
            ticket_ids=tuple(ticket.ticket_id for ticket in tickets),
        )

    def group_totals(self, dimension: str) -> dict[str, GroupTotal]:
        groups = sorted({
            group for ticket in self.tickets.values()
            for dim, group in ticket.allocations if dim == dimension
        })
        return {group: self.group_total(dimension, group)
                for group in groups}

    def report(self) -> dict[str, Any]:
        """Return a serializable report that can be recomputed from scratch."""
        groups = {
            dimension: {
                group: {
                    'original_total': str(total.original_total),
                    'booked_total': str(total.booked_total),
                    'ticket_ids': list(total.ticket_ids),
                    'ticket_count': total.ticket_count,
                }
                for group, total in self.group_totals(dimension).items()
            }
            for dimension in DIMENSIONS
        }
        tickets = {
            ticket_id: {
                'event_id': ticket.event_id,
                'issue_id': ticket.issue_id,
                'amount': ticket.original_text,
                'amount_type': ticket.amount_type,
                'scale': ticket.value_scale,
                'declared_scale': ticket.declared_scale,
                'declared_format': ticket.declared_format,
                'original_sign': ticket.amount.as_tuple().sign,
                'original_representation': (
                    ticket.original_representation
                ),
                'allocations': dict(ticket.allocations),
            }
            for ticket_id, ticket in self.tickets.items()
        }
        return {
            'tickets': tickets,
            'groups': groups,
            'quarantine': [
                {
                    'event_id': item.event_id,
                    'ticket_id': item.ticket_id,
                    'issue_id': item.issue_id,
                    'reason': item.reason,
                    'amount_type': item.amount_type,
                    'declared_scale': item.declared_scale,
                    'declared_format': item.declared_format,
                    'original_representation': (
                        item.original_representation
                    ),
                }
                for item in self.quarantine
            ],
        }


def make_exchange(name: str = 'settlement'):
    exchange = Exchange(name, type='direct')
    queue = Queue(f'{name}.inbox', exchange=exchange, routing_key=name)
    return exchange, queue


def consume(
    connection: Connection,
    queue: Queue,
    limit: int,
) -> list[Message]:
    """Consume exactly ``limit`` real Kombu messages and acknowledge them."""
    messages: list[Message] = []

    def callback(body, message):
        messages.append(message)
        message.ack()

    with Consumer(connection, [queue], callbacks=[callback], accept=['json']):
        while len(messages) < limit:
            connection.drain_events(timeout=2)
    return messages


def write_archive(path: str | Path, messages: Iterable[Message]) -> Path:
    path = Path(path)
    path.write_text(
        json.dumps(
            [archive_message(message) for message in messages],
            indent=2,
            ensure_ascii=False,
        ),
        encoding='utf-8',
    )
    return path


def read_archive(path: str | Path) -> list[dict[str, Any]]:
    return json.loads(Path(path).read_text(encoding='utf-8'))


def recompute_report(report: Mapping[str, Any]) -> dict[str, Any]:
    """Recalculate group totals using only the stored original values."""
    grouped: dict[tuple[str, str], list[tuple[str, Decimal]]] = {}
    for ticket_id, ticket in report['tickets'].items():
        allocations = ticket.get('allocations') or {}
        for dimension in DIMENSIONS:
            group = allocations.get(dimension)
            if group is not None:
                grouped.setdefault((dimension, group), []).append(
                    (ticket_id, Decimal(ticket['amount']))
                )

    result: dict[str, Any] = {dimension: {} for dimension in DIMENSIONS}
    for (dimension, group), entries in sorted(grouped.items()):
        original = sum((value for _, value in entries), Decimal('0'))
        result[dimension][group] = {
            'original_total': str(original),
            'booked_total': str(original.quantize(
                CENT, rounding=ROUND_HALF_UP,
            )),
            'ticket_ids': [ticket_id for ticket_id, _ in entries],
            'ticket_count': len(entries),
        }
    return result


def demo(connection_uri: str = 'memory:///') -> dict[str, Any]:
    """Publish two legal half-cent tickets and one undeclared ticket."""
    exchange, queue = make_exchange()
    payloads = [
        {
            'event_id': 'event-decimal',
            'ticket_id': 'ticket-decimal',
            'issue_id': 'issue-decimal',
            'amount': Decimal('0.0050'),
            'original_value': Decimal('0.0050'),
            'declared_scale': 4,
            'allocations': {
                'payment-batch': 'batch-1',
                'shift': 'shift-1',
            },
        },
        {
            'event_id': 'event-text',
            'ticket_id': 'ticket-text',
            'issue_id': 'issue-text',
            'amount': '0.005',
            'original_value': '0.005',
            'declared_scale': 3,
            'allocations': {
                'payment-batch': 'batch-1',
                'shift': 'shift-1',
            },
        },
        {
            'event_id': 'event-unscaled',
            'ticket_id': 'ticket-unscaled',
            'issue_id': 'issue-unscaled',
            'amount': '0.005',
            'original_value': '0.005',
            'allocations': {
                'payment-batch': 'batch-1',
                'shift': 'shift-1',
            },
        },
    ]
    with Connection(connection_uri) as connection:
        producer = connection.Producer(serializer='json')
        for payload in payloads:
            producer.publish(
                payload,
                exchange=exchange,
                routing_key=exchange.name,
                declare=[queue],
            )
        messages = consume(connection, queue, len(payloads))

    book = SettlementBook()
    for message in messages:
        book.settle_many(observations_from_message(message))
    report = book.report()
    report['demo'] = {
        'batch_total': str(book.group_total(
            'payment-batch', 'batch-1',
        ).booked_total),
        'wire_bodies': [
            message.body.decode('utf-8')
            if isinstance(message.body, bytes) else message.body
            for message in messages
        ],
    }
    return report


if __name__ == '__main__':
    print(json.dumps(demo(), indent=2, ensure_ascii=False))
