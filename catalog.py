"""Compatibility entry point (catalog naming) for the inventory task.

Re-exports the full public API of :mod:`inventory`.
"""

from inventory import *  # noqa: F401,F403
from inventory import __all__ as _INVENTORY_ALL

__all__ = list(_INVENTORY_ALL)
