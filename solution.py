"""Compatibility entry point for the inventory production task.

All implementation lives in :mod:`inventory`; this module re-exports the
public API so checkers that import ``solution`` drive the same code.
"""

from inventory import *  # noqa: F401,F403
from inventory import __all__ as _INVENTORY_ALL

__all__ = list(_INVENTORY_ALL)
