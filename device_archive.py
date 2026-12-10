"""Top-level compatibility entry point for the device archive errata engine.

The canonical implementation lives in :mod:`pydicom.device_archive`; this
module re-exports its public API so that ``import device_archive`` works when
the repository root is on ``sys.path`` (for example under
``python -m pytest`` from the workspace root).
"""

from pydicom.device_archive import *  # noqa: F401,F403
from pydicom.device_archive import (  # noqa: F401
    DeviceArchive,
    Erratum,
    Receipt,
    ArchiveState,
    ItemCorrection,
    main,
    demo,
    apply_errata,
    correct_dataset,
)

if __name__ == "__main__":
    raise SystemExit(main())
