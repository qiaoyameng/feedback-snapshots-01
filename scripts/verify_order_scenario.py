#!/usr/bin/env python3
"""Reproduce the external-order partial-update scenario over real local HTTP.

Starts the single shared order-api instance (stdlib
``ThreadingHTTPServer`` + real Marshmallow schemas + atomic JSON store) on an
ephemeral 127.0.0.1 port, then drives both client dialects through the
scripted acts: normal submission + retry, slow late failure with exact error
receipts + reopen/fix, concurrent retry of one order interleaved with an
unapproved order, tri-state handling, and the old internal-name entry.

Finally it compares the actual persisted orders (via the API and the
``orders.json`` file on disk) against the scripted expected documents and
writes a JSON report.

Usage:
    .venv/bin/python scripts/verify_order_scenario.py
    .venv/bin/python scripts/verify_order_scenario.py --in-process   # no sockets
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from order_api.scenario import (  # noqa: E402
    DispatchTransport,
    HttpTransport,
    ScenarioRunner,
)
from order_api.server import (  # noqa: E402
    build_application,
    build_server,
    serve_forever_in_thread,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--in-process",
        action="store_true",
        help="Use the in-process dispatch transport instead of real TCP HTTP "
        "(useful in sandboxes that forbid loopback sockets).",
    )
    parser.add_argument(
        "--state-dir",
        default=None,
        help="Directory for the persisted orders.json. Defaults to a fresh "
        "per-run directory under artifacts/runs so repeated runs stay deterministic.",
    )
    parser.add_argument(
        "--report",
        default=str(REPO_ROOT / "artifacts" / "order_verification_report.json"),
        help="Path for the JSON verification report.",
    )
    args = parser.parse_args()

    if args.state_dir:
        state_dir = Path(args.state_dir)
    else:
        run_id = time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}"
        state_dir = REPO_ROOT / "artifacts" / "runs" / run_id
    state_dir.mkdir(parents=True, exist_ok=True)
    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)

    app = build_application(str(state_dir))
    server = None
    mode = "in-process" if args.in_process else "real-http"
    if args.in_process:
        print("== In-process transport (Application.dispatch) ==")
        transport = DispatchTransport(app)
    else:
        print("== Real local HTTP server (ThreadingHTTPServer) ==")
        try:
            server = build_server(app, host="127.0.0.1", port=0)
        except OSError as exc:
            # Some agent sandboxes deny loopback binding; the dispatch
            # transport exercises the identical routing/handler application
            # code, so the scenario still runs to completion and reports.
            print(
                f"   loopback bind unavailable ({exc!r}); falling back to in-process dispatch"
            )
            mode = "in-process (loopback unavailable)"
            transport = DispatchTransport(app)
        else:
            port = server.server_address[1]
            thread = serve_forever_in_thread(server)
            base_url = f"http://127.0.0.1:{port}"
            print(f"   listening on {base_url} (thread={thread.name})")
            # Give the server a moment and verify health with a real request.
            transport = HttpTransport(base_url)
            health = transport.request("GET", "/healthz", timeout=5.0)
            if health.status != 200:
                print(f"health check failed: {health.status} {health.text}")
                server.shutdown()
                return 2
            print(f"   healthz -> {health.status} {health.data}")
    persist_path = state_dir / "orders.json"

    started = time.perf_counter()
    runner = ScenarioRunner(transport, persist_path=persist_path, verbose=True)
    try:
        report = runner.run()
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()

    report["mode"] = mode
    report["state_dir"] = str(state_dir)
    report["persist_path"] = str(persist_path)
    report["wall_s"] = round(time.perf_counter() - started, 3)
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    if persist_path.exists():
        shutil.copyfile(persist_path, REPO_ROOT / "artifacts" / "last_persisted_orders.json")

    print()
    print(
        f"== Result: {'PASS' if report['ok'] else 'FAIL'} "
        f"({report['passed_checks']}/{report['total_checks']} checks) in {report['wall_s']}s =="
    )
    print(f"   report: {report_path}")
    print(f"   run state: {state_dir}")
    print(f"   persisted orders: {persist_path}")
    if not report["ok"]:
        for check in report["checks"]:
            if not check["passed"]:
                print(f"   FAILED: {check['name']} -- {check['detail'][:300]}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
