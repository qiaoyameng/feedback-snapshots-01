"""Top-level ``errata`` compatibility entry point."""

from pydicom.errata import *  # noqa: F401,F403
from pydicom.errata import main  # noqa: F401

if __name__ == "__main__":
    raise SystemExit(main())
