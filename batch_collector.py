"""Top-level compatibility shim for ``batch_collector``."""

from xlrd.batchflow import *  # noqa: F401,F403
from xlrd.batchflow import (  # noqa: F401
    BatchFlow,
    BatchCollector,
    BatchCollectionService,
    CollectionJob,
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
