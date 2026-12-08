"""Solution entry point for the versioned material-vocabulary task.

Re-exports the canonical :mod:`material_vocab` API; the runnable verification
scripts are ``performance/vocab_benchmark.py`` (100k-entry errata gates) and
``tests/test_material_vocab_parity.py`` (native loader differential tests).
"""

from vocab import *  # noqa: F403
from vocab import __version__


def main() -> None:
    from material_vocab import run_random_parity

    report = run_random_parity(trials=40)
    print(f"material_vocab {__version__}: parity trials={report.trials} "
          f"rows={report.rows_compared} failures={len(report.failures)}")
    if report.failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
