#  Copyright 2018-Present The CloudEvents Authors
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain a
#    copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""
Crash-resilient daily settlement (日结) on top of the CloudEvents SDK.

The package consumes real CloudEvents delivered through an inbox, tracks one
consumption position per source, deduplicates late revisions across snapshot and
increment boundaries, and seals versioned, cryptographically signed manifests
that can be reopened and verified at any later time.
"""

from cloudevents.settlement.engine import (
    ReopenedSettlement,
    SettlementEngine,
    SettlementIncompleteError,
    SettlementIntegrityError,
)
from cloudevents.settlement.exceptions import (
    ReceiptsPendingError,
    SettlementError,
)
from cloudevents.settlement.inbox import EventInbox
from cloudevents.settlement.model import (
    EvidenceRecord,
    Manifest,
    Receipt,
    SourceGap,
    SourceRange,
    canonical_json,
    sign_payload,
    verify_signature,
)

__all__ = [
    "EventInbox",
    "EvidenceRecord",
    "Manifest",
    "Receipt",
    "ReceiptsPendingError",
    "ReopenedSettlement",
    "SettlementEngine",
    "SettlementError",
    "SettlementIncompleteError",
    "SettlementIntegrityError",
    "SourceGap",
    "SourceRange",
    "canonical_json",
    "sign_payload",
    "verify_signature",
]
