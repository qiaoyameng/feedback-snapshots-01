"""Deterministic local topic used by the consumer-recovery diagnostic."""

from __future__ import annotations

from typing import Any, Iterator

from cloudevents.core.bindings.kafka import KafkaMessage, to_binary_event
from cloudevents.core.v1.event import CloudEvent

TOPIC = "ledger-operations"
PARTITIONS = 8
OFFSETS_PER_PARTITION = 12_500
DEFAULT_EVENTS = PARTITIONS * OFFSETS_PER_PARTITION  # 100,000
PRE_TAIL_OFFSETS = 12_200
TAIL_OFFSETS = OFFSETS_PER_PARTITION - PRE_TAIL_OFFSETS
BATCH_SIZE = 100

NORMAL_TYPE = "com.example.ledger.entry"
CORRECTION_TYPE = "com.example.ledger.correction"

# Holes that survive the interrupted process.  The older operation is absent
# from the acceptance table while newer offsets in the same partition have a
# durable receipt.
HOLES: dict[int, range] = {
    0: range(230, 250),
    1: range(100, 200),
    2: range(150, 160),
    6: range(11_900, 11_950),
}

# Partition 0's unfinished batch did durably accept its first 30 records.
PARTIAL_WRITE = {0: range(200, 230)}

# An authorized correction lives inside partition 0's hole; a forged one sits
# in partition 3 and must never reach the business table.
AUTHORIZED_CORRECTION = (0, 240)
CORRECTION_BASE = (0, 140)
CORRECTION_BIZKEY = "acct-140"
CORRECTION_TOKEN = "auth-acct-140-v1"
UNAUTHORIZED_CORRECTION = (3, 777)
UNAUTHORIZED_BIZKEY = "acct-3877"
UNAUTHORIZED_TOKEN = "forged-acct-3877-v1"

# A delayed confirmation request from the previous successor worker.  It is
# delivered after the recovery process has been assigned generation 3, and its
# single payload carries commits for two partitions.
STALE_ACK = {
    "partition": 2,
    "offset": 12_599,
    "generation": 2,
    "worker": "successor-2",
}
STALE_ACK_CROSS_PARTITION = 6

# Partitions handed to the successor after the crash, at a new group generation.
REASSIGNED_PARTITIONS = (2, 6)
REASSIGNED_PARTITION = 2
REASSIGNED_AT_OFFSET = 150
REASSIGNED_GENERATION = 2
IN_FLIGHT_OFFSETS = range(150, 160)

# Post-restart assignment.
RECOVERY_GENERATION = 3
BASELINE_GENERATION = 0
SEED_GENERATION = 1


def is_authorized_correction(partition: int, offset: int) -> bool:
    return (partition, offset) == AUTHORIZED_CORRECTION


def is_unauthorized_correction(partition: int, offset: int) -> bool:
    return (partition, offset) == UNAUTHORIZED_CORRECTION


def event_for(partition: int, offset: int) -> CloudEvent:
    """Build the CloudEvent at a topic position.

    Most positions are ordinary ledger entries keyed by account.  Four
    positions around the crash hold corrections, an in-flight write and the
    base revision a correction refers to.
    """
    index = partition * OFFSETS_PER_PARTITION + offset
    bizkey = f"acct-{index}"
    revision = 0
    event_type = NORMAL_TYPE
    authorization: str | None = None
    based_on: str | None = None

    if is_authorized_correction(partition, offset):
        bizkey = CORRECTION_BIZKEY
        revision = 1
        event_type = CORRECTION_TYPE
        authorization = CORRECTION_TOKEN
        based_on = f"evt-{CORRECTION_BASE[0]}-{CORRECTION_BASE[1]}"
    elif is_unauthorized_correction(partition, offset):
        bizkey = UNAUTHORIZED_BIZKEY
        revision = 1
        event_type = CORRECTION_TYPE
        authorization = UNAUTHORIZED_TOKEN
        based_on = f"evt-3-{offset - 1}"
    elif (partition, offset) == CORRECTION_BASE:
        bizkey = CORRECTION_BIZKEY

    attributes: dict[str, Any] = {
        "specversion": "1.0",
        "id": f"evt-{partition}-{offset}",
        "source": "/ledger-producer",
        "type": event_type,
        "subject": bizkey,
        "datacontenttype": "application/json",
        "bizseq": index,
        "revision": revision,
        "partition": partition,
        "offset": offset,
    }
    if authorization is not None:
        attributes["authorization"] = authorization
    if based_on is not None:
        attributes["basedon"] = based_on

    data: dict[str, Any] = {
        "account": bizkey,
        "amount": (index % 5000) + 1,
        "revision": revision,
        "event": attributes["id"],
    }
    if based_on is not None:
        data["basedon"] = based_on

    return CloudEvent(attributes, data)


def message_for(partition: int, offset: int) -> KafkaMessage:
    event = event_for(partition, offset)
    return to_binary_event(event, key_mapper=lambda e: e.get_extension("subject"))


def iter_messages(
    partition: int, start: int, stop: int
) -> Iterator[tuple[int, KafkaMessage]]:
    for offset in range(start, stop):
        yield offset, message_for(partition, offset)
