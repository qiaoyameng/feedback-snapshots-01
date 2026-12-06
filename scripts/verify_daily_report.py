#!/usr/bin/env python3
"""End-to-end verification of the daily report against the local HTTP sample.

This is the acceptance entry point for the task's "用本机 HTTP 样例验证"
requirement.  In TCP mode it:

1. starts ``python -m daily_report.sample_server`` (a real loopback HTTP
   server emulating the GitLab v4 API with scripted faults);
2. drives ``python -m daily_report.cli run`` as a subprocess for each saga;
3. inspects the SQLite store and the generated JSON/CSV/Markdown reports;
4. exercises the crash window with a real ``os._exit`` interruption and a
   restart against the same round/database;
5. asserts every required invariant (dedup, dual provenance, observation
   order, transient recovery, duplicate redelivery, persistent loss with
   missing range + last success page + new head, tag completion, 404
   confirmed deletion vs 500 unobserved, restart convergence).

Usage (from the repository root, with the project venv)::

    .venv/bin/python scripts/verify_daily_report.py              # auto
    .venv/bin/python scripts/verify_daily_report.py --mode tcp   # force real HTTP
    .venv/bin/python scripts/verify_daily_report.py --mode inprocess

``auto`` uses TCP when loopback bind is permitted and otherwise runs the
pytest acceptance suite (which drives the identical scenario dispatcher
through the real python-gitlab client via the responses transport).
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from daily_report.identity import BRANCH, TAG, RefKey  # noqa: E402
from daily_report.sample_server import (  # noqa: E402
    BASE,
    NEW_HEAD,
    OLD_HEAD,
    SHARED,
    TAG_HEAD,
    can_bind_loopback,
)
from daily_report.store import ReportStore  # noqa: E402

OLD_MID = "ab" * 20
TAG_MID = "d1" * 20
EXPECTED_SHAS = {OLD_HEAD, OLD_MID, SHARED, BASE, TAG_HEAD, TAG_MID}


class Checker:
    def __init__(self) -> None:
        self.failures: list[str] = []
        self.passed = 0

    def expect(self, condition: bool, label: str, detail: Any = "") -> None:
        if condition:
            self.passed += 1
            print(f"  PASS  {label}")
        else:
            self.failures.append(f"{label} :: {detail}")
            print(f"  FAIL  {label} :: {detail}")

    def section(self, title: str) -> None:
        print(f"\n=== {title} ===")


class ServerProcess:
    def __init__(self, scenario: str, roster: str, log_dir: Path) -> None:
        self.scenario = scenario
        self.roster = roster
        self.log_path = log_dir / f"sample-{scenario}-{uuid.uuid4().hex[:6]}.log"
        self._log = self.log_path.open("wb")
        self.proc: subprocess.Popen[bytes] | None = None
        self.base_url: str | None = None
        self.port: int | None = None

    def start(self) -> "ServerProcess":
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "daily_report.sample_server",
                "--port",
                "0",
                "--scenario",
                self.scenario,
                "--roster",
                self.roster,
            ],
            cwd=str(REPO),
            stdout=subprocess.PIPE,
            stderr=self._log,
        )
        assert self.proc.stdout is not None
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError(
                f"sample server {self.scenario} exited early; see {self.log_path}\n"
                + self.log_path.read_text(errors="replace")[-2000:]
            )
        ready = json.loads(line.decode().removeprefix("READY ").strip())
        self.base_url = ready["base_url"]
        self.port = ready["port"]
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"{self.base_url}/health", timeout=1) as resp:
                    if resp.status == 200:
                        return self
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("sample server health check timed out")

    def _request(self, method: str, path: str, body: dict | None = None) -> Any:
        assert self.base_url
        data = json.dumps(body or {}).encode() if body is not None else None
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method=method,
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())

    def control(self, action: str, body: dict | None = None) -> dict:
        return self._request("POST", f"/__control/{action}", body)

    def state(self) -> dict:
        return self._request("GET", "/__control/state")

    def requests(self) -> list[dict]:
        return self._request("GET", "/__control/requests")["requests"]

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self._log.close()

    def __enter__(self) -> "ServerProcess":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()


def run_cli(
    workdir: Path,
    url: str,
    *extra: str,
    timeout: int = 180,
) -> subprocess.CompletedProcess[str]:
    cmd = [
        sys.executable,
        "-m",
        "daily_report.cli",
        "run",
        "--url",
        url,
        "--project",
        "42",
        "--workdir",
        str(workdir),
        "--per-page",
        "2",
        "--max-attempts",
        "4",
        "--retry-delay",
        "0",
        *extra,
    ]
    return subprocess.run(
        cmd, cwd=str(REPO), capture_output=True, text=True, timeout=timeout
    )


def load_round_report(workdir: Path, round_id: str) -> dict:
    path = workdir / "reports" / round_id / "report.json"
    return json.loads(path.read_text(encoding="utf-8"))


def ref_row(report: dict, kind: str, name: str) -> dict:
    rows = [
        r for r in report["ref_observations"]
        if r["ref_kind"] == kind and r["ref_name"] == name
    ]
    assert len(rows) == 1, f"expected one {kind}:{name}, found {len(rows)}"
    return rows[0]


def expected_source_tuples(sha: str, report: dict) -> set[tuple[str, str, int]]:
    commit = next(c for c in report["commits"] if c["sha"] == sha)
    return {(s["ref_kind"], s["ref_name"], s["page"]) for s in commit["sources"]}


# ---------------------------------------------------------------- saga A


def verify_transient(checker: Checker, root: Path) -> None:
    checker.section("场景 A：强推 + 旧链第二页暂时失败 + 恢复 + 重复送达 + 同名标签共享提交")
    workdir = root / "a-state"
    workdir.mkdir()
    with ServerProcess("saga-transient", "release", root) as server:
        proc = run_cli(workdir, server.base_url, "--round-id", "saga-a")
        checker.expect(proc.returncode == 0, "CLI 首轮成功退出", proc.stderr[-1000:])
        if proc.returncode != 0:
            print(proc.stdout, proc.stderr)
            return
        summary = json.loads(proc.stdout)
        checker.expect(summary["status"] == "completed", "本轮状态 completed", summary)
        checker.expect(summary["scan_count"] == 2, "两个引用各一行", summary["scan_count"])
        checker.expect(summary["commits_in_round"] == 6, "去重提交 6 个",
                       summary["commits_in_round"])

        report = load_round_report(workdir, "saga-a")
        branch = ref_row(report, BRANCH, "release")
        tag = ref_row(report, TAG, "release")

        checker.expect(branch["observation_order"] == 1, "分支观察顺序=1")
        checker.expect(tag["observation_order"] == 2, "同名标签观察顺序=2")
        checker.expect(branch["ref_key"] != tag["ref_key"], "同名分支/标签键不同")
        checker.expect(branch["status"] == "complete", "旧链分支完整完成", branch["status"])
        checker.expect(branch["start_head"] == OLD_HEAD, "分支起始头=旧头",
                       branch["start_head"][:12])
        checker.expect(branch["end_head"] == OLD_HEAD, "分支结束头=最后核到的旧头",
                      branch["end_head"][:12])
        checker.expect(branch["last_success_page"] == 2, "分支最后成功页=2",
                       branch["last_success_page"])
        checker.expect(
            [(o["type"], o["page"]) for o in branch["observation_sequence"]]
            == [("ref_resolve", None), ("commits_page", 1), ("commits_page", 2)],
            "分支观察序列=解析头→第1页→第2页",
            branch["observation_sequence"],
        )
        checker.expect(tag["status"] == "complete" and tag["end_head"] == TAG_HEAD,
                       "同名标签保持原值并完整完成", tag["end_head"][:12])
        checker.expect(
            [o["page"] for o in tag["observation_sequence"] if o["type"] == "commits_page"]
            == [1, 2],
            "标签两页都取到",
        )

        shas = {c["sha"] for c in report["commits"]}
        checker.expect(shas == EXPECTED_SHAS, "提交集合=旧链4+标签新增2",
                       sorted(s[:8] for s in shas))
        checker.expect(
            expected_source_tuples(SHARED, report)
            == {(BRANCH, "release", 2), (TAG, "release", 2)},
            "共享提交 SHARED 归属分支第2页与标签第2页",
            expected_source_tuples(SHARED, report),
        )
        checker.expect(
            expected_source_tuples(BASE, report)
            == {(BRANCH, "release", 2), (TAG, "release", 2)},
            "共同基底 BASE 同样被两方采到",
        )
        for commit in report["commits"]:
            checker.expect(len(commit["sha"]) == 40, "完整 SHA 记录", commit["sha"])

        state = server.state()
        checker.expect(state["fault_attempts"].get(f"{OLD_HEAD}|2") == 3,
                       "旧链第2页共请求3次（2次503+1次成功）",
                       state["fault_attempts"])
        page2 = [
            r["status"] for r in server.requests()
            if r["path"] == "/projects/42/repository/commits"
            and r["query"].get("ref_name") == OLD_HEAD
            and str(r["query"].get("page")) == "2"
        ]
        checker.expect(page2 == [503, 503, 200], "第2页故障序列 503,503,200", page2)
        checker.expect(state["force_pushed"] is True, "读完第1页后发生强推")
        checker.expect(state["branch_heads"]["release"] == NEW_HEAD,
                       "服务端分支当前头已变为新头")

        # Explicit redelivery of the saved page 1 through the idempotent store.
        store = ReportStore(workdir / "report.db")
        try:
            key = RefKey("42", BRANCH, "release")
            batch_key = ReportStore.batch_key_for("saga-a", key, OLD_HEAD, 1)
            payload = store.get_page_payload(batch_key)
            checker.expect(payload is not None and len(payload) == 2,
                           "第1页批次已持久化")
            prov_before = store.conn.execute(
                "SELECT COUNT(*) FROM commit_provenance WHERE round_id='saga-a'"
            ).fetchone()[0]
            replay = store.save_page_batch("saga-a", key, OLD_HEAD, 1, payload)
            prov_after = store.conn.execute(
                "SELECT COUNT(*) FROM commit_provenance WHERE round_id='saga-a'"
            ).fetchone()[0]
            checker.expect(replay.duplicated is True, "重复送达识别为同一批次")
            checker.expect(store.count_commits("42") == 6, "重放后提交仍为6条")
            checker.expect(prov_before == prov_after == 8,
                           "重放后归属仍为8条，无多出归属", (prov_before, prov_after))
        finally:
            store.close()

        for name in ("report.json", "commits.csv", "ref_observations.csv", "daily_report.md"):
            path = Path(summary["output_files"][
                {"report.json": "json", "commits.csv": "commits_csv",
                 "ref_observations.csv": "refs_csv", "daily_report.md": "markdown"}[name]
            ])
            checker.expect(path.exists(), f"报告产物存在：{name}")


# ---------------------------------------------------------------- saga B


def verify_persistent(checker: Checker, root: Path) -> None:
    checker.section("场景 B：续页永久不可用 → 缺失范围/最后成功页/新头；标签完成；删除与未观测分开")
    workdir = root / "b-state"
    workdir.mkdir()
    with ServerProcess("baseline", "full", root) as server:
        base = run_cli(workdir, server.base_url, "--round-id", "baseline",
                       "--max-attempts", "3")
        checker.expect(base.returncode == 0, "基线轮（注册全部引用）成功", base.stderr[-800:])

        server.control("arm", {"scenario": "saga-persistent"})
        server.control("roster", {"roster": "gap"})

        daily = run_cli(workdir, server.base_url, "--round-id", "daily",
                        "--max-attempts", "3")
        checker.expect(daily.returncode == 0, "日报轮 CLI 正常结束（缺口写入报告）",
                       daily.stderr[-1000:])
        if daily.returncode != 0:
            print(daily.stdout, daily.stderr)
            return
        summary = json.loads(daily.stdout)
        checker.expect(summary["status"] == "partial", "轮次状态 partial", summary)
        checker.expect((summary["partial"], summary["deleted"], summary["unobserved"],
                        summary["complete"]) == (1, 1, 1, 1),
                       "统计 partial=1 deleted=1 unobserved=1 complete=1", summary)

        report = load_round_report(workdir, "daily")
        branch = ref_row(report, BRANCH, "release")
        tag = ref_row(report, TAG, "release")
        gone = ref_row(report, BRANCH, "gone")
        mystery = ref_row(report, BRANCH, "mystery")

        checker.expect(branch["status"] == "partial", "分支标记 partial")
        checker.expect(branch["start_head"] == OLD_HEAD, "分支起始头保留旧头")
        checker.expect(branch["last_success_page"] == 1, "最后成功页=1",
                       branch["last_success_page"])
        checker.expect(branch["missing_pages"] == [2], "缺失页范围=[2]",
                       branch["missing_pages"])
        checker.expect(bool(branch["missing_range"]) and "2" in branch["missing_range"]
                       and "1" in branch["missing_range"],
                       "缺失范围文案含缺失页与最后成功页", branch["missing_range"])
        checker.expect(branch["end_head"] == NEW_HEAD, "仍列出新头作为结束头",
                       branch["end_head"][:12])
        checker.expect(branch["head_changed"] is True, "起始头≠结束头")
        checker.expect(
            any(o["type"] == "head_recheck" and o["outcome"] == "ok"
                and o["head_sha"] == NEW_HEAD for o in branch["observation_sequence"]),
            "新头由独立复核观察记录",
        )
        checker.expect(
            not any(o["type"] == "commits_page" and o["page"] == 2
                    for o in branch["observation_sequence"]),
            "失败的第2页不产生提交页观察",
        )

        checker.expect(tag["status"] == "complete" and tag["end_head"] == TAG_HEAD
                       and tag["last_success_page"] == 2,
                       "完整标签本轮照常完成", tag["status"])

        checker.expect(gone["status"] == "deleted_confirmed", "gone=确认删除")
        g = gone["observation_sequence"][0]
        checker.expect(g["type"] == "deletion_check" and g["outcome"] == "not_found"
                       and g["http_status"] == 404,
                       "删除仅来自实际核对请求 404", g)
        checker.expect(mystery["status"] == "unobserved", "mystery=仍未观测")
        m = mystery["observation_sequence"][0]
        checker.expect(m["type"] == "deletion_check" and m["outcome"] == "error"
                       and m["http_status"] == 500,
                       "500 核对失败不计删除", m)

        store = ReportStore(workdir / "report.db")
        try:
            conn = store.conn
            gone_reg = conn.execute(
                "SELECT registry_status, deleted_round, last_known_head FROM refs "
                "WHERE project_key='42' AND kind='branch' AND name='gone'"
            ).fetchone()
            mys_reg = conn.execute(
                "SELECT registry_status, deleted_round, last_known_head FROM refs "
                "WHERE project_key='42' AND kind='branch' AND name='mystery'"
            ).fetchone()
            checker.expect(gone_reg[0] == "deleted_confirmed" and gone_reg[1] == "daily"
                           and gone_reg[2] == "f0" * 20,
                           "登记表 gone 已确认删除且保留旧头", tuple(gone_reg))
            checker.expect(mys_reg[0] == "active" and mys_reg[1] is None
                           and mys_reg[2] == "f1" * 20,
                           "登记表 mystery 仍 active（未观测）", tuple(mys_reg))
            gone_attempts = conn.execute(
                "SELECT COUNT(*) FROM http_attempts WHERE round_id='daily' AND ref_name='gone'"
            ).fetchone()[0]
            mys_attempts = conn.execute(
                "SELECT COUNT(*) FROM http_attempts WHERE round_id='daily' AND ref_name='mystery'"
            ).fetchone()[0]
            p2_attempts = conn.execute(
                "SELECT COUNT(*) FROM http_attempts WHERE round_id='daily' "
                "AND obs_type='commits_page' AND page=2"
            ).fetchone()[0]
            checker.expect(gone_attempts == 0, "404 不重试")
            checker.expect(mys_attempts == 3, "500 核对按边界重试3次", mys_attempts)
            checker.expect(p2_attempts == 3, "续页失败重试3次", p2_attempts)
        finally:
            store.close()

        md = (workdir / "reports" / "daily" / "daily_report.md").read_text(encoding="utf-8")
        checker.expect("确认删除" in md and "未观测" in md,
                       "Markdown 报告分开呈现确认删除与未观测")


# ---------------------------------------------------------------- saga C


def verify_crash_restart(checker: Checker, root: Path) -> None:
    checker.section("场景 C：保存一页后、记录进度前被中断；重启得到同一批已确认事实")
    crash_dir = root / "c-state"
    clean_dir = root / "d-state"
    crash_dir.mkdir()
    clean_dir.mkdir()

    with ServerProcess("saga-crash", "release", root) as server_c:
        crashed = run_cli(
            crash_dir, server_c.base_url,
            "--round-id", "crash", "--crash-after-page-save", "1",
        )
        checker.expect(crashed.returncode == 73,
                       "崩溃注入进程以约定退出码 73 中断", crashed.returncode)

        db = crash_dir / "report.db"
        store = ReportStore(db)
        try:
            scan = store.get_scan("crash", RefKey("42", BRANCH, "release"))
            checker.expect(scan is not None and scan["last_success_page"] == 0,
                           "中断点：进度游标仍为 0", scan and scan["last_success_page"])
            checker.expect(scan["start_head"] == OLD_HEAD, "起始头已持久化")
            batches = store.conn.execute(
                "SELECT COUNT(*) FROM page_batches WHERE round_id='crash'"
            ).fetchone()[0]
            commits = store.count_commits("42")
            prov = store.conn.execute(
                "SELECT COUNT(*) FROM commit_provenance WHERE round_id='crash'"
            ).fetchone()[0]
            checker.expect(batches == 1 and commits == 2 and prov == 2,
                           "中断前第1页事实已落库（1批次/2提交/2归属）",
                           (batches, commits, prov))
        finally:
            store.close()

        resumed = run_cli(crash_dir, server_c.base_url, "--round-id", "crash")
        checker.expect(resumed.returncode == 0, "重启续跑成功", resumed.stderr[-1000:])
        if resumed.returncode != 0:
            print(resumed.stdout, resumed.stderr)
            return

        store_c = ReportStore(db)
        try:
            crash_shas = store_c.all_commit_shas("42")
            crash_attr = store_c.attribution_tuples("crash")
            crash_scans = {
                (r["kind"], r["name"]): (
                    r["status"], r["start_head"], r["end_head"], r["last_success_page"]
                )
                for r in store_c.list_scans("crash")
            }
            prov_rows = store_c.conn.execute(
                "SELECT COUNT(*) FROM commit_provenance"
            ).fetchone()[0]
            prov_distinct = store_c.conn.execute(
                "SELECT COUNT(*) FROM (SELECT DISTINCT project_key, sha, obs_id "
                "FROM commit_provenance)"
            ).fetchone()[0]
        finally:
            store_c.close()

        page1_redeliveries = [
            r for r in server_c.requests()
            if r["path"] == "/projects/42/repository/commits"
            and r["query"].get("ref_name") == OLD_HEAD
            and str(r["query"].get("page")) == "1"
        ]
        checker.expect(len(page1_redeliveries) >= 2,
                       "重启后旧第1页被再次送达（≥2 次请求）",
                       len(page1_redeliveries))
        checker.expect(all(r["status"] == 200 for r in page1_redeliveries),
                       "重复页均正常送达")

    with ServerProcess("saga-crash", "release", root) as server_d:
        clean = run_cli(clean_dir, server_d.base_url, "--round-id", "clean")
        checker.expect(clean.returncode == 0, "干净参考轮成功", clean.stderr[-800:])
        store_d = ReportStore(clean_dir / "report.db")
        try:
            clean_shas = store_d.all_commit_shas("42")
            clean_attr = store_d.attribution_tuples("clean")
            clean_scans = {
                (r["kind"], r["name"]): (
                    r["status"], r["start_head"], r["end_head"], r["last_success_page"]
                )
                for r in store_d.list_scans("clean")
            }
        finally:
            store_d.close()

    checker.expect(crash_shas == clean_shas == EXPECTED_SHAS,
                   "重启后提交集合与干净轮完全一致",
                   f"crash={len(crash_shas)} clean={len(clean_shas)}")
    checker.expect(crash_attr == clean_attr, "重启后归属事实与干净轮完全一致")
    checker.expect(crash_scans == clean_scans, "重启后引用行状态/头尾/页与干净轮一致",
                   crash_scans)
    checker.expect(prov_rows == prov_distinct == 8,
                   "无重复提交或重复归属", (prov_rows, prov_distinct))

    report = load_round_report(crash_dir, "crash")
    branch = ref_row(report, BRANCH, "release")
    checker.expect(branch["status"] == "complete" and branch["end_head"] == OLD_HEAD,
                   "崩溃轮最终分支完整且结束头为旧头")


def run_inprocess(checker: Checker) -> int:
    checker.section("套接字受限环境：运行 tests/daily_report 验收套件（同一调度内核）")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/daily_report", "-q", "-o", "addopts="],
        cwd=str(REPO),
    )
    checker.expect(proc.returncode == 0, "pytest tests/daily_report 全部通过",
                   f"rc={proc.returncode}")
    return proc.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("auto", "tcp", "inprocess"), default="auto")
    parser.add_argument("--keep", action="store_true", help="keep the temp work directory")
    args = parser.parse_args(argv)

    mode = args.mode
    if mode == "auto":
        mode = "tcp" if can_bind_loopback() else "inprocess"
    print(f"verify_daily_report mode={mode} python={sys.executable}")

    checker = Checker()
    if mode == "inprocess":
        rc = run_inprocess(checker)
        print("\n" + ("VERIFY OK" if not checker.failures and rc == 0 else "VERIFY FAILED"))
        return 0 if not checker.failures and rc == 0 else 1

    root = Path(tempfile.mkdtemp(prefix="daily-report-verify-"))
    print(f"workdir={root}")
    try:
        verify_transient(checker, root)
        verify_persistent(checker, root)
        verify_crash_restart(checker, root)
    except Exception as exc:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        checker.failures.append(f"orchestration exception: {exc}")
    finally:
        if args.keep:
            print(f"kept workdir: {root}")
        else:
            shutil.rmtree(root, ignore_errors=True)

    print(f"\n{checker.passed} checks passed, {len(checker.failures)} failed")
    if checker.failures:
        print("VERIFY FAILED:")
        for failure in checker.failures:
            print(" -", failure)
        return 1
    print("VERIFY OK: 本机 HTTP 样例全部场景验证通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
