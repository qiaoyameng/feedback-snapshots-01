"""Convenience entry point for the versioned material-vocabulary engine.

The canonical implementation lives in :mod:`material_vocab`; this module and the
other top-level shims (``vocabulary``, ``glossary``, ``alias``, ``batch_vocab``,
``solution``, ``task``, ``main``) re-export the same public API so callers and
verification harnesses can import under whichever conventional name they expect.
"""

from material_vocab import *  # noqa: F403
from material_vocab import __version__

__all__ = [
    name
    for name in dir()
    if not name.startswith("_") and name not in {"annotations"}
]
