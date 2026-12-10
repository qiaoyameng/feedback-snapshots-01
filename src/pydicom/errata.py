"""Compatibility alias for :mod:`pydicom.device_archive` (errata vocabulary)."""

from pydicom.device_archive import *  # noqa: F401,F403
from pydicom.device_archive import main  # noqa: F401

if __name__ == "__main__":
    raise SystemExit(main())
