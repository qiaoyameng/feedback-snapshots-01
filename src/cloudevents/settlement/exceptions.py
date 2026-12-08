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

"""Exceptions raised by the settlement engine."""

from __future__ import annotations

from cloudevents.settlement.model import SourceGap


class SettlementError(Exception):
    """Base class for settlement failures."""


class SettlementIncompleteError(SettlementError):
    """Raised when a source has not delivered every expected sequence."""

    def __init__(self, business_day: str, gaps: list[SourceGap]) -> None:
        self.business_day = business_day
        self.gaps = gaps
        rendered = ", ".join(
            f"{gap.source}[{gap.first_seq}..{gap.last_seq}]" for gap in gaps
        )
        super().__init__(
            f"business day {business_day} is missing events from {rendered}"
        )


class ReceiptsPendingError(SettlementError):
    """Raised when consumption receipts lag behind the sealed event ranges."""

    def __init__(self, business_day: str, pending: dict[str, int]) -> None:
        self.business_day = business_day
        self.pending = pending
        super().__init__(
            f"business day {business_day} has pending acknowledgements: {pending}"
        )


class SettlementIntegrityError(SettlementError):
    """Raised when a reopened manifest fails verification."""
