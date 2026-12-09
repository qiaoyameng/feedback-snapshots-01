"""Alias module for :mod:`joblib.quantile_audit`.

The canonical implementation lives in :mod:`joblib.quantile_audit`; this module
re-exports the same public API so that either descriptive name can be used.
"""

from joblib.quantile_audit import (
    MEMORY_BUDGET_MIB,
    REPORT_SCHEMA,
    AuditLedger,
    CorrectionTargetNotFound,
    IngestResult,
    MissingMeasurementId,
    QuantileAuditError,
    ReportAlreadyIssued,
    ReportVerificationError,
    ShardFormatError,
    canonical_value_key,
    compact_report,
    decimal_sort_key,
    main,
    nearest_rank,
    nearest_rank_summary,
    peak_rss_mib,
    quantile_ranks,
    run_pipeline,
    run_quantile_audit,
    write_demo_dataset,
)

__all__ = [
    "REPORT_SCHEMA",
    "MEMORY_BUDGET_MIB",
    "QuantileAuditError",
    "ShardFormatError",
    "MissingMeasurementId",
    "CorrectionTargetNotFound",
    "ReportAlreadyIssued",
    "ReportVerificationError",
    "canonical_value_key",
    "decimal_sort_key",
    "nearest_rank",
    "quantile_ranks",
    "nearest_rank_summary",
    "AuditLedger",
    "IngestResult",
    "write_demo_dataset",
    "run_pipeline",
    "run_quantile_audit",
    "peak_rss_mib",
    "compact_report",
    "main",
]

if __name__ == "__main__":
    import sys

    sys.exit(main())
