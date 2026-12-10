"""Compatibility entry point: ``xlrd.batch_pipeline`` re-exports batchflow."""

from .batchflow import *  # noqa: F401,F403
from .batchflow import (  # noqa: F401
    BatchFlow,
    BatchCoordinator,
    DeliveryManager,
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
