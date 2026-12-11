"""Run the quality-confirmation sample with ``python -m``."""

from .scenario import main

if __name__ == "__main__":
    import asyncio
    import json
    import sys

    target = sys.argv[1] if len(sys.argv) > 1 else None
    print(json.dumps(asyncio.run(main(target)), indent=2, sort_keys=True))
