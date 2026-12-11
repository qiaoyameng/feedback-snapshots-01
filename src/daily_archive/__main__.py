"""Allow ``python -m daily_archive`` to run the command line interface."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
