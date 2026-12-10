"""Compatibility entry point: ``xlrd.batch_delivery`` re-exports batchflow."""

from .batchflow import *  # noqa: F401,F403
from .batchflow import (  # noqa: F401
    BatchFlow,
    BatchDeliveryService,
    BatchDeliveryManager,
    FileReceiver,
    DownstreamReceiver,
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
