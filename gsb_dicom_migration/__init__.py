"""GSB-1109-PERSONAL-63021 DICOM private-option migration toolkit.

Implements the scenario described in the task prompt: migrating fictional
pixel-free device options from vendor private DICOM items to governed new
standard items while keeping both offline terminal generations readable,
with approval-aware writeback, collision-safe wiring and an archive workflow
that issues a single receipt only after both export sets are verified.

Public entry points:

* :func:`run_demo` -- build the canonical corpus, simulate interruption and
  resume the archive, producing all artifacts and the receipt.
* :func:`build_config` / :func:`build_world` -- construct the scenario.
* :class:`ArchiveCoordinator` -- drive build/resume/query yourself.
"""

from .archive import ArchiveCoordinator, MigrationInterrupted
from .catalog import (
    TerminalProfile,
    build_vr_hints,
    load_config,
    load_old_profile,
    save_config_bundle,
)
from .model import (
    ScenarioConfig,
    SegmentSpec,
    SourceMapping,
    WiringDirective,
)
from .rules import (
    RuleError,
    build_record_plan,
    detect_collision,
    evaluate_delivery_gate,
    evaluate_segment,
    reconcile_physical_object,
)
from .scenario import (
    BATCH_ID,
    DEFAULT_ROOT,
    build_config,
    build_corpus,
    build_expectations,
    build_old_profile,
    build_world,
    run_demo,
)
from .source import SourceDocument
from .verify import ReadbackExpectation, verify_legacy_product, verify_new_product

__version__ = "1.0.0"

__all__ = [
    "ArchiveCoordinator",
    "MigrationInterrupted",
    "TerminalProfile",
    "build_vr_hints",
    "load_config",
    "load_old_profile",
    "save_config_bundle",
    "ScenarioConfig",
    "SegmentSpec",
    "SourceMapping",
    "WiringDirective",
    "RuleError",
    "build_record_plan",
    "detect_collision",
    "evaluate_delivery_gate",
    "evaluate_segment",
    "reconcile_physical_object",
    "BATCH_ID",
    "DEFAULT_ROOT",
    "build_config",
    "build_corpus",
    "build_expectations",
    "build_old_profile",
    "build_world",
    "run_demo",
    "SourceDocument",
    "ReadbackExpectation",
    "verify_legacy_product",
    "verify_new_product",
    "__version__",
]
