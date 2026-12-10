"""Auditable batch collection and delivery alongside the classic xlrd import path.

Public entry points:

* :class:`BatchFlow` — orchestrator for intake, bounded page storage, batch
  assembly, checkpointed delivery and receipt-based recovery.
* :class:`FileReceiver` — the downstream receiving station with persistent
  batch receipts.
* :class:`BatchSpec` / :class:`Manifest` — stable batch declarations.
* :func:`load_manifest` — manifest loading (JSON/CSV/directory/inline).
* :func:`extract_page_data` — parse one old XLS work page via xlrd.
* :class:`PageStore` / :class:`ResourceLedger` — spill-to-disk page store with
  a bounded resident cache and resource records.
* :func:`main` — the ``python -m xlrd.batchflow`` command line.
"""

from __future__ import annotations

from .journal import EventLog, ResourceLedger
from .manifest import Manifest, load_manifest, spec_from_mapping
from .model import (
    ALL_STATES,
    STATE_COMPLETE,
    STATE_DELIVERED,
    STATE_DISPATCHING,
    STATE_WAITING,
    BatchFlowError,
    BatchSpec,
    CrashSimulated,
    IngestResult,
    PageData,
    PageIdentityError,
    Receipt,
    RecoveryReport,
    page_key,
)
from .pages import PageStore, extract_page_data, resolve_identity
from .receiver import FileReceiver
from .service import BatchFlow, BatchFlowConfigurationError

__all__ = [
    "BatchFlow",
    "BatchFlowConfigurationError",
    "BatchFlowError",
    "BatchSpec",
    "CrashSimulated",
    "EventLog",
    "FileReceiver",
    "IngestResult",
    "Manifest",
    "PageData",
    "PageIdentityError",
    "PageStore",
    "Receipt",
    "RecoveryReport",
    "ResourceLedger",
    "STATE_COMPLETE",
    "STATE_DELIVERED",
    "STATE_DISPATCHING",
    "STATE_WAITING",
    "ALL_STATES",
    "extract_page_data",
    "load_manifest",
    "main",
    "page_key",
    "recover",
    "recover_state",
    "recover_workdir",
    "resolve_identity",
    "run_collection",
    "spec_from_mapping",
    # conventional aliases
    "BatchCollector",
    "BatchCollection",
    "BatchCollectionService",
    "BatchDeliveryService",
    "BatchDeliveryManager",
    "CollectionJob",
    "BatchManager",
    "BatchCoordinator",
    "BatchRunner",
    "Collector",
    "DeliveryManager",
    "DownstreamReceiver",
    "ReceivingStation",
    "ResourceTracker",
    "ResourceMonitor",
    "PageCache",
]

__version__ = "1.0.0"

# Conventional aliases for the orchestrator and station.
BatchCollector = BatchFlow
BatchCollection = BatchFlow
BatchCollectionService = BatchFlow
BatchDeliveryService = BatchFlow
BatchDeliveryManager = BatchFlow
CollectionJob = BatchFlow
BatchManager = BatchFlow
BatchCoordinator = BatchFlow
Collector = BatchFlow
DeliveryManager = BatchFlow
BatchRunner = BatchFlow
DownstreamReceiver = FileReceiver
ReceivingStation = FileReceiver
ResourceTracker = ResourceLedger
ResourceMonitor = ResourceLedger
PageCache = PageStore


def run_collection(inbox: str, workdir: str, *, receiver_dir: str | None = None,
                   manifest: object = None, resident_limit: int = 3,
                   fault_hook=None) -> dict:
    """Convenience one-shot entry: recover, scan the inbox and deliver."""
    flow = BatchFlow(
        workdir, inbox=inbox, receiver_dir=receiver_dir, manifest=manifest,
        resident_limit=resident_limit, fault_hook=fault_hook,
    )
    return flow.collect()


def recover_workdir(workdir: str, *, inbox: str | None = None,
                    receiver_dir: str | None = None) -> dict:
    """Open an existing work directory and reconcile it against receipts."""
    flow = BatchFlow(workdir, inbox=inbox, receiver_dir=receiver_dir)
    report = flow.recover()
    return {"recovery": report.to_dict(), "audit": flow.audit()}


recover_state = recover_workdir
recover = recover_workdir


def main(argv: list[str] | None = None) -> int:
    from .cli import main as cli_main

    return cli_main(argv)

