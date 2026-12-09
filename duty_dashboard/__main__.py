"""Allow ``python -m duty_dashboard`` to build and verify the dashboards."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
