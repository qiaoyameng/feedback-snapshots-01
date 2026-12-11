"""Trial calculation and sign-off-gated formal publication ledger.

This package implements the GSB1109-PERSONAL-63106 workflow:

* trial runs (试算) are readable for night analysis with received area data;
* formal publications (正式汇总/正式刊物) are gated on every area (A and B)
  signing off (签收);
* provisional trial values (B temporary 4) can never feed a formal release;
* equal-named trial runs keep distinct identities (run id + input fingerprint);
* recovery reuses existing A verification results and only completes missing
  B sign-off;
* releases are append-only: reopening the database yields exactly one
  6 -> 8 publication transition;
* every trial output and formal release traces back to its stored inputs.

The public entry point is :class:`TrialLedger`; the JSON CLI is
``python -m trial_ledger --help``.
"""

from .cli import main as cli_main
from .errors import (
    SignoffConflictError,
    SignoffRequiredError,
    TrialLedgerError,
    TrialRunStateError,
    ValidationError,
)
from .scenario import run_scenario, seed_initial_state
from .service import TrialLedger
from .store import (
    DEFAULT_DB_PATH,
    REQUIRED_AREAS,
    SCENARIO_ID,
    TRIAL_NAME,
    content_hash,
    utc_now_iso,
)

__version__ = "1.0.0"

__all__ = [
    "TrialLedger",
    "run_scenario",
    "seed_initial_state",
    "cli_main",
    "TrialLedgerError",
    "ValidationError",
    "SignoffRequiredError",
    "SignoffConflictError",
    "TrialRunStateError",
    "DEFAULT_DB_PATH",
    "REQUIRED_AREAS",
    "SCENARIO_ID",
    "TRIAL_NAME",
    "content_hash",
    "utc_now_iso",
    "__version__",
]
