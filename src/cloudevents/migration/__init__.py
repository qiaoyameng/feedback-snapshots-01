"""
CloudEvents v0.3 -> v1 migration ledger.

A evidence-preserving migration layer for the CloudEvents Python SDK that
provides:

- dual reception of v0.3 and v1 events over the real HTTP and Kafka bindings;
- truthful time evidence (provable instant, original UTC offset, pending
  state) instead of the SDK's decode-time ``now`` default for missing time;
- cross-binding replica merge keyed by ``(source, id)`` with idempotent
  delivery fingerprints and append-only time evidence;
- signed, verified late time supplements that assign the correct business
  date only after valid credentials;
- persisted entry modes (dual reception / withdrawn new entry / v1 only);
- a transactional outbox, crash-point injection and idempotent recovery;
- full vs incremental historical review with persistent read accounting
  (incremental supplement reads <= 1/10 of a full recomputation).

Quick start::

    from cloudevents.migration import MigrationGateway

    gateway = MigrationGateway("migration.sqlite3")
    result = gateway.receive_http(http_message)  # real SDK HTTPMessage
    fact = gateway.get_time_fact(result.event_key)
    print(fact.status, fact.provable_time, fact.original_offset_minutes,
          fact.business_date)

Run the local 100k-event acceptance drill::

    python -m cloudevents.migration.drill run --events 100000
"""

from __future__ import annotations

from cloudevents.migration.errors import (
    EntryWithdrawnError,
    EventNotFoundError,
    InjectedCrash,
    MigrationError,
    SupplementVerificationError,
    WireDecodeError,
)
from cloudevents.migration.gateway import (
    ENTRY_DUAL,
    ENTRY_LEGACY_V03,
    ENTRY_V1_ONLY,
    OUTCOME_ACCEPTED,
    OUTCOME_DUPLICATE,
    OUTCOME_REPLICA,
    OUTCOME_SUPPLEMENTED,
    BindingRead,
    CrashHook,
    EntryMode,
    EventIdentity,
    IngestResult,
    MigrationGateway,
    ModeChange,
    ReadBackView,
    RecoveryReport,
    SupplementResult,
)
from cloudevents.migration.legacy import LegacyEntryLedger, LegacyProjection
from cloudevents.migration.replay import compare_gateway_to_replay, independent_replay
from cloudevents.migration.review import HistoricalReview, ReviewReport
from cloudevents.migration.signing import (
    IssuerKey,
    IssuerRegistry,
    TimeSupplement,
    issue_supplement,
)
from cloudevents.migration.store import MigrationStore, ReadMeter, ReadUsage
from cloudevents.migration.time_evidence import (
    BINDING_HTTP,
    BINDING_KAFKA,
    KIND_ORIGINAL,
    KIND_SUPPLEMENT,
    MODE_BINARY,
    MODE_STRUCTURED,
    STATUS_PENDING,
    STATUS_PROVEN,
    STATUS_SUPPLEMENTED,
    EvidenceRevisionView,
    TimeFact,
    WireTime,
    business_date_for,
    format_offset,
    parse_time_token,
)
from cloudevents.migration.wire import (
    WireMessage,
    decode_preserving,
    extract_time_token,
    from_core_http,
    from_core_kafka,
    from_public_http,
    from_public_kafka,
    project_v03_json,
)

# Descriptive aliases for callers that prefer service/ledger naming.
MigrationService = MigrationGateway
MigrationLedger = MigrationGateway
MigrationCoordinator = MigrationGateway

__all__ = [
    # errors
    "MigrationError",
    "EventNotFoundError",
    "EntryWithdrawnError",
    "SupplementVerificationError",
    "WireDecodeError",
    "InjectedCrash",
    # gateway / service
    "MigrationGateway",
    "MigrationService",
    "MigrationLedger",
    "MigrationCoordinator",
    "EntryMode",
    "ENTRY_DUAL",
    "ENTRY_LEGACY_V03",
    "ENTRY_V1_ONLY",
    "EventIdentity",
    "IngestResult",
    "SupplementResult",
    "RecoveryReport",
    "ModeChange",
    "BindingRead",
    "ReadBackView",
    "CrashHook",
    "OUTCOME_ACCEPTED",
    "OUTCOME_REPLICA",
    "OUTCOME_DUPLICATE",
    "OUTCOME_SUPPLEMENTED",
    # legacy sink
    "LegacyEntryLedger",
    "LegacyProjection",
    # evidence model
    "TimeFact",
    "WireTime",
    "EvidenceRevisionView",
    "STATUS_PENDING",
    "STATUS_PROVEN",
    "STATUS_SUPPLEMENTED",
    "KIND_ORIGINAL",
    "KIND_SUPPLEMENT",
    "BINDING_HTTP",
    "BINDING_KAFKA",
    "MODE_BINARY",
    "MODE_STRUCTURED",
    "parse_time_token",
    "business_date_for",
    "format_offset",
    # signing
    "IssuerKey",
    "IssuerRegistry",
    "TimeSupplement",
    "issue_supplement",
    # wire boundary
    "WireMessage",
    "extract_time_token",
    "decode_preserving",
    "project_v03_json",
    "from_core_http",
    "from_core_kafka",
    "from_public_http",
    "from_public_kafka",
    # store / review / replay
    "MigrationStore",
    "ReadMeter",
    "ReadUsage",
    "HistoricalReview",
    "ReviewReport",
    "independent_replay",
    "compare_gateway_to_replay",
]
