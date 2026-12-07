"""End-to-end demo of the resumable project scanner.

Each collection phase runs as a separate OS process so the mid-page crash
and the restart are genuine.  The fake upstream is file-backed (see
fake_upstream.py) so it is shared across those processes; python-gitlab
issues real HTTP requests against it through a requests transport adapter.

Scenarios:

* ``main``:      round 1 crashes after confirming id 4; the upstream then
                 deletes 7, adds 13 and restarts (expiring the successor
                 URL).  The resumed run re-reads 2 and 4 (de-duplicated),
                 proves 7 absent via a direct GET, confirms 9 and 12, and
                 leaves 13 for the next round, which a third run books.
* ``transient``: same crash, but the direct re-check of 7 keeps failing
                 with HTTP 500.  The scan of the range still completes and
                 9/12 are confirmed, while 7's receipt stays
                 ``pending_review`` -- visibly distinct from the round's
                 ``range_scan: complete`` receipt.

Usage:
    python3 demo.py [main] [transient]
    python3 demo.py collect --url URL --state-dir DIR --upstream-dir DIR \
        [--crash-after ID]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import fake_upstream

PAGE_SIZE = 3


# ---------------------------------------------------------------------------
# child process: one collection run
# ---------------------------------------------------------------------------
def collect_cmd(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--upstream-dir", required=True)
    parser.add_argument("--crash-after", type=int, default=None)
    args = parser.parse_args(argv)

    sys.path.insert(0, str(HERE / "_stubs"))  # offline requests_toolbelt stub
    sys.path.insert(0, str(HERE.parent))  # repo root, for the gitlab package
    import gitlab
    from collector import ResumableProjectScanner

    gl = gitlab.Gitlab(
        args.url, private_token="demo-token", retry_transient_errors=False
    )
    gl.session.mount("http://", fake_upstream.FakeGitLabAdapter(args.upstream_dir))
    scanner = ResumableProjectScanner(
        gl, args.state_dir, page_size=PAGE_SIZE, recheck_attempts=2
    )
    if args.crash_after is not None:

        def crash(pid: int) -> None:
            if pid == args.crash_after:
                print(f"*** process dies right after confirming {pid} ***", flush=True)
                os._exit(1)

        scanner.on_project_confirmed = crash
    scanner.run_round()
    return 0


# ---------------------------------------------------------------------------
# orchestrator
# ---------------------------------------------------------------------------
def run_collect(
    state_dir: Path, upstream_dir: Path, crash_after: int | None = None
) -> None:
    cmd = [
        sys.executable,
        str(HERE / "demo.py"),
        "collect",
        "--url",
        fake_upstream.BASE_URL,
        "--state-dir",
        str(state_dir),
        "--upstream-dir",
        str(upstream_dir),
    ]
    if crash_after is not None:
        cmd += ["--crash-after", str(crash_after)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    for line in proc.stdout.splitlines():
        print(f"    | {line}")
    if proc.stderr.strip():
        print(proc.stderr)
    if crash_after is not None:
        assert proc.returncode != 0, "expected the crashed run to exit non-zero"
        assert "process dies" in proc.stdout, proc.stdout
        print(f"    -> process exited with code {proc.returncode} (simulated crash)")
    else:
        assert proc.returncode == 0, f"collector run failed: {proc.stderr}"


def show_receipts(state_dir: Path) -> list[dict]:
    receipts = [
        json.loads(line)
        for line in (state_dir / "receipts.jsonl").read_text().splitlines()
    ]
    print("  receipts (receipts.jsonl):")
    for rec in receipts:
        rec = {k: v for k, v in rec.items() if k != "ts"}
        print(f"    {json.dumps(rec, sort_keys=True)}")
    return receipts


def show_state(state_dir: Path) -> dict:
    state = json.loads((state_dir / "state.json").read_text())
    print(f"  restartable progress ({state_dir / 'state.json'}):")
    print("    " + json.dumps(state, sort_keys=True))
    return state


def show_requests(upstream_dir: Path) -> None:
    print("  actual requests (all runs, in order):")
    for i, req in enumerate(fake_upstream.read_request_log(upstream_dir), 1):
        query = f"?{req['query']}" if req["query"] else ""
        print(f"    {i:2d}. {req['method']} {req['path']}{query} -> {req['status']}")


def scenario_main(work: Path) -> None:
    state_dir, upstream_dir = work / "state", work / "upstream"
    fake_upstream.init_upstream(upstream_dir, [2, 4, 7, 9, 12])

    print("== round 1, run 1: crashes mid-page (upper bound 12) ==")
    run_collect(state_dir, upstream_dir, crash_after=4)

    print("== upstream changes while we are down: delete 7, add 13, restart ==")
    fake_upstream.delete_project(upstream_dir, 7)
    fake_upstream.add_project(upstream_dir, 13)
    fake_upstream.rotate_nonce(upstream_dir)

    expired_link = next(
        link
        for link in fake_upstream.issued_next_links(upstream_dir)
        if "sort=asc" in link
    )
    session = fake_upstream.make_session(upstream_dir)
    resp = session.get(expired_link, timeout=5)
    print(f"    replay of the round-1 successor URL -> HTTP {resp.status_code}")
    assert resp.status_code == 410

    print("== round 1, run 2: resume from durable state ==")
    run_collect(state_dir, upstream_dir)

    print("== round 2, run 3: new round books id 13 ==")
    run_collect(state_dir, upstream_dir)

    print("== results ==")
    show_requests(upstream_dir)
    receipts = show_receipts(state_dir)
    state = show_state(state_dir)

    confirmed = [r["id"] for r in receipts if r.get("status") == "confirmed"]
    assert confirmed == [2, 4, 9, 12, 13], confirmed
    for pid in (2, 4):
        assert confirmed.count(pid) == 1
    absent = [r for r in receipts if r.get("status") == "absent"]
    assert [r["id"] for r in absent] == [7]
    r13 = [r for r in receipts if r.get("id") == 13 and r.get("status") == "confirmed"]
    assert r13 and r13[0]["round"] == 2
    assert state["page_cursor"] == 13 and state["observed_pending"] == []
    print("  all assertions passed")


def scenario_transient(work: Path) -> None:
    state_dir, upstream_dir = work / "state", work / "upstream"
    fake_upstream.init_upstream(upstream_dir, [2, 4, 7, 9, 12])

    print("== round 1, run 1: crashes mid-page (upper bound 12) ==")
    run_collect(state_dir, upstream_dir, crash_after=4)

    print("== upstream: delete 7, add 13, restart; GET /projects/7 keeps failing ==")
    fake_upstream.delete_project(upstream_dir, 7)
    fake_upstream.add_project(upstream_dir, 13)
    fake_upstream.rotate_nonce(upstream_dir)
    fake_upstream.fail_next_lookups(upstream_dir, 7, times=10)

    print("== round 1, run 2: resume; 7's re-check hits transient errors ==")
    run_collect(state_dir, upstream_dir)

    print("== results ==")
    show_requests(upstream_dir)
    receipts = show_receipts(state_dir)
    state = show_state(state_dir)

    confirmed = [r["id"] for r in receipts if r.get("status") == "confirmed"]
    assert confirmed == [2, 4, 9, 12], confirmed
    pending = [r for r in receipts if r.get("status") == "pending_review"]
    assert [r["id"] for r in pending] == [7]
    assert not [r for r in receipts if r.get("status") == "absent"]
    round_receipts = [r for r in receipts if r.get("type") == "round"]
    assert round_receipts[-1]["range_scan"] == "complete"
    assert round_receipts[-1]["pending_review"] == [7]
    assert state["scan_complete"] and state["observed_pending"] == [7]
    print("  all assertions passed")


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "collect":
        sys.exit(collect_cmd(sys.argv[2:]))
    scenarios = {"main": scenario_main, "transient": scenario_transient}
    names = sys.argv[1:] or ["main", "transient"]
    for name in names:
        print(f"######## scenario: {name} ########")
        work = HERE / "_demo_out" / name
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        scenarios[name](work)
        print()


if __name__ == "__main__":
    main()
