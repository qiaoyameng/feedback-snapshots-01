"""Root-level shim for the quantile audit CLI/library.

The maintained implementation is :mod:`joblib.quantile_audit`; this file lets
verification scripts that put the repository root on ``sys.path`` use
``import quantile_audit`` and run ``python quantile_audit.py``.
"""

from joblib.quantile_audit import (
    AuditLedger,
    QuantileAuditError,
    main,
    nearest_rank_summary,
    run_quantile_audit,
    write_demo_dataset,
)

__all__ = [
    "AuditLedger",
    "QuantileAuditError",
    "main",
    "nearest_rank_summary",
    "run_quantile_audit",
    "write_demo_dataset",
]

if __name__ == "__main__":
    import sys

    sys.exit(main())
