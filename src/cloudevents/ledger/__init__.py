#  Copyright 2018-Present The CloudEvents Authors
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""Dual-ledger accounting for revisioned CloudEvents.

The package keeps two independently auditable ledgers over the same append-only
envelope journal:

* the **receipt-day ledger** buckets an event on the local date when its
  original publication was received and never changes, so the historical
  receipt record is fully preserved;
* the **business-day ledger** buckets an event on the local date derived from
  the trusted CloudEvents ``time`` attribute of its latest confirmed
  revision. Events without a trusted business time stay queryable but occupy no
  business-day cell until evidence arrives.

Revisions (corrections carrying the same ``id`` and a higher ``corrseq``
extension) are committed through a recoverable transaction. A read can only
ever observe the original publication or a confirmed correction, and a
cross-day correction flips the two affected business-day cells together.
"""

from cloudevents.ledger.ledger import (
    AuditReport,
    DualLedger,
    LedgerEntry,
    StaleRevisionError,
)
from cloudevents.ledger.store import MemoryStorage, ShelveStorage, Storage
from cloudevents.ledger.wire import (
    ReopenedEnvelope,
    make_wire_message,
    open_wire_event,
    parse_timestamp,
)

__all__ = [
    "AuditReport",
    "DualLedger",
    "LedgerEntry",
    "MemoryStorage",
    "ReopenedEnvelope",
    "ShelveStorage",
    "StaleRevisionError",
    "Storage",
    "make_wire_message",
    "open_wire_event",
    "parse_timestamp",
]
