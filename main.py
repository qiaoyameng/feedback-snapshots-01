"""Command-line demo/self-check and compatibility entry point.

Re-exports the public :mod:`material_vocab` API like the other top-level shims;
running ``python main.py`` executes a small native-parity self-check.
"""

from solution import main
from vocab import *  # noqa: F403
from vocab import __version__  # noqa: F401

if __name__ == "__main__":
    main()
