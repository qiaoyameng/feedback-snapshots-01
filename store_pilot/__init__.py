"""Top-level convenience package for the store-pilot toolkit.

The canonical implementation lives in :mod:`datasette.store_pilot` so it is
always importable from the editable Datasette install. The submodules in this
package are thin re-export shims, giving callers the conventional
``import store_pilot`` / ``from store_pilot.engine import ...`` surface when the
repository root is on ``sys.path`` (pytest / ``python -m``) or after
``pip install -e .``.
"""

from datasette.store_pilot import (
    AnalysisError,
    DrawWindow,
    UpdateReport,
    WindowCache,
    analyze_window,
    analyze_window_with_cache,
    build_demo_database,
    build_perf_database,
    connect_pilot_db,
    enumerate_space,
    init_pilot_db,
    load_analysis,
    resend_all_observations,
    update_district,
)
from datasette.store_pilot.cli import main
from datasette.store_pilot import analyze_pilot, run_analysis

__all__ = [
    "AnalysisError",
    "DrawWindow",
    "UpdateReport",
    "WindowCache",
    "analyze_window",
    "analyze_window_with_cache",
    "analyze_pilot",
    "run_analysis",
    "build_demo_database",
    "build_perf_database",
    "connect_pilot_db",
    "enumerate_space",
    "init_pilot_db",
    "load_analysis",
    "main",
    "resend_all_observations",
    "update_district",
]

__version__ = "1.0.0"
