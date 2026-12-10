"""Compatibility entry point: ``xlrd.batch`` re-exports :mod:`xlrd.batchflow`."""

from .batchflow import *  # noqa: F401,F403
from .batchflow import (  # noqa: F401
    BatchFlow,
    BatchCollector,
    BatchCollectionService,
    BatchDeliveryService,
    BatchSpec,
    FileReceiver,
    Manifest,
    PageStore,
    ResourceLedger,
    extract_page_data,
    load_manifest,
    main,
    page_key,
    recover_workdir,
    run_collection,
)
