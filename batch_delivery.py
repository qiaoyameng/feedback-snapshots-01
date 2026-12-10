"""Top-level compatibility shim for ``batch_delivery``.

The implementation lives in :mod:`xlrd.batchflow`; this module exists so the
capability is importable as a standalone top-level module next to the old
Excel import path.
"""

from xlrd.batchflow import *  # noqa: F401,F403
from xlrd.batchflow import (  # noqa: F401
    BatchFlow,
    BatchDeliveryService,
    BatchDeliveryManager,
    FileReceiver,
    BatchSpec,
    Manifest,
    PageStore,
    ResourceLedger,
    load_manifest,
    extract_page_data,
    main,
    run_collection,
    recover_workdir,
)

if __name__ == "__main__":
    raise SystemExit(main())
