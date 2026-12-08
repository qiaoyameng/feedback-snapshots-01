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

"""Exception types raised by the inventory recovery subsystem."""

from __future__ import annotations


class InventoryError(Exception):
    """Base class for inventory recovery errors."""


class InvalidEventError(InventoryError):
    """Raised when an inbound CloudEvent fails envelope or payload validation."""


class UnauthorizedSourceError(InventoryError):
    """Raised when a source signs a proof outside its approved scope."""

    def __init__(self, source: str, warehouse: str, category: str) -> None:
        super().__init__(
            f"source '{source}' is not authorized for scope "
            f"({warehouse}, {category})"
        )
        self.source = source
        self.warehouse = warehouse
        self.category = category


class RecoveryError(InventoryError):
    """Raised when a recovery run cannot be completed durably."""
