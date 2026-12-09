# Copyright 2009-present MongoDB, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Exceptions raised by the BSON package."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bson.batch import BSONBatchRecord


class BSONError(Exception):
    """Base class for all BSON exceptions."""


class InvalidBSON(BSONError):
    """Raised when trying to create a BSON object from invalid data."""


class TruncatedBSONStream(InvalidBSON):
    """Raised when a BSON stream ends inside a declared document.

    The stream contains one or more complete documents followed by a
    partial document whose declared size extends past the end of the
    buffer. The complete documents remain accessible through
    :attr:`records` so callers can distinguish a physically truncated
    batch tail from a document that is structurally valid but rejected
    on business grounds.

    .. versionadded:: 4.20.2
    """

    def __init__(self, message: str, records: list[BSONBatchRecord]) -> None:
        super().__init__(message)
        self._records = records

    @property
    def records(self) -> list[BSONBatchRecord]:
        """The complete records that precede the truncated tail."""
        return self._records


class InvalidBSONDocument(InvalidBSON):
    """Raised when a complete BSON document fails to decode.

    Unlike :class:`TruncatedBSONStream`, the document's framing (its
    declared size and trailing terminator) is intact; its contents are
    malformed or otherwise unreadable. The offending record is available
    through :attr:`record`.

    .. versionadded:: 4.20.2
    """

    def __init__(self, message: str, record: BSONBatchRecord) -> None:
        super().__init__(message)
        self._record = record

    @property
    def record(self) -> BSONBatchRecord:
        """The complete but undecodable record that caused the failure."""
        return self._record


class InvalidStringData(BSONError):
    """Raised when trying to encode a string containing non-UTF8 data."""


class InvalidDocument(BSONError):
    """Raised when trying to create a BSON object from an invalid document."""

    def __init__(self, message: str, document: Any | None = None) -> None:
        super().__init__(message)
        self._document = document

    @property
    def document(self) -> Any:
        """The invalid document that caused the error.

        .. versionadded:: 4.16
        """
        return self._document


class InvalidId(BSONError):
    """Raised when trying to create an ObjectId from invalid data."""
