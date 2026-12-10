"""Top-level ``batchflow`` package alias for ``python -m batchflow``."""

from xlrd.batchflow import *  # noqa: F401,F403
from xlrd.batchflow import (  # noqa: F401
    BatchFlow,
    FileReceiver,
    BatchSpec,
    Manifest,
    PageStore,
    ResourceLedger,
    load_manifest,
    main,
    run_collection,
    recover_workdir,
)
