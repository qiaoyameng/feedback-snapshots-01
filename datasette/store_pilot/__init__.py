"""Store-pilot paired randomization analysis for Datasette.

This package implements the store pilot trial analysis described by the
GSB1109-PERSONAL-62966 task:

* paired stores, equal-weight pair pass-rate differences;
* lottery tickets as the true randomization unit (several pairs may share one
  ticket and therefore flip together in every feasible allocation);
* exact two-sided randomization probabilities checked against the ticket
  registry (legal allocations + original chances), with the tail containing
  every allocation whose pair-difference statistic is at least as extreme as
  the observed one;
* versioned trial results so an old approved version can be reopened with its
  then-current sample and design, while a newly signed late result only moves
  the relevant observation window;
* per-window cache isolation for concurrent draw windows;
* streaming, district-scoped incremental updates with bounded memory.

The engine itself only depends on the Python standard library so it can be used
from pytest, CLI scripts and the Datasette plugin routes alike.
"""

from .engine import (
    AnalysisError,
    analyze_window,
    build_allocation_space,
    enumerate_space,
    load_analysis,
)
from .seed import build_demo_database, build_perf_database
from .storage import (
    UpdateReport,
    connect_pilot_db,
    init_pilot_db,
    resend_all_observations,
    update_district,
)
from .windows import DrawWindow, WindowCache, analyze_window_with_cache

run_analysis = analyze_window
analyze_pilot = analyze_window

__all__ = [
    "AnalysisError",
    "DrawWindow",
    "WindowCache",
    "analyze_window",
    "analyze_window_with_cache",
    "analyze_pilot",
    "run_analysis",
    "build_allocation_space",
    "build_demo_database",
    "build_perf_database",
    "connect_pilot_db",
    "enumerate_space",
    "init_pilot_db",
    "load_analysis",
    "resend_all_observations",
    "update_district",
    "UpdateReport",
]

__version__ = "1.0.0"
