import multiprocessing
import os
import subprocess
import sys

import pytest

from joblib import Parallel, delayed
from joblib._resume import (
    COMPUTED,
    CONFIRMED,
    FAILED,
    PENDING,
    UNCONFIRMED,
    IncompleteResultsError,
    ResumeLedger,
    ResumeTaskError,
    task_fingerprint,
)


def identity(x):
    return x


def config_task(x):
    return {"answer": x}


def square(x):
    return x * x


def zero_value(x):
    zero_value.calls += 1
    return 0


zero_value.calls = 0


FAIL_BAD = [2]
FAIL_CALLS = []


def flaky(x):
    FAIL_CALLS.append(x)
    if x in FAIL_BAD:
        raise ValueError(f"task {x} failed")
    return x * x


def _run_in_subprocess(script, cwd):
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=cwd,
        env={**os.environ, "PYTHONPATH": cwd},
        capture_output=True,
        text=True,
    )


def test_ledger_inventory_and_duplicate_collapse(tmp_path):
    ledger = ResumeLedger(tmp_path / "ledger")
    tasks = [delayed(identity)(1), delayed(identity)(1), delayed(identity)(2)]

    dispatch, preloaded, fingerprint_by_id = ledger.prepare(tasks)

    assert dispatch == [tasks[0], tasks[2]]
    assert preloaded == []
    report = ledger.report()
    assert report["expected_shards"] == 2
    assert report["raw_occurrences"] == 3
    assert report["statuses"] == {PENDING: 2}
    assert len(fingerprint_by_id) == 3

    ledger.record_result(task_fingerprint(tasks[0]), 0)
    ledger.confirm(task_fingerprint(tasks[0]))
    ledger.record_result(task_fingerprint(tasks[2]), 2)
    ledger.confirm(task_fingerprint(tasks[2]))

    report = ledger.report()
    assert report["expected_shards"] == 2
    assert report["physical_records"] == 2
    assert report["statuses"] == {CONFIRMED: 2}
    assert report["complete"] is True


def test_confirmed_zero_stays_readable_and_is_not_recomputed(tmp_path):
    zero_value.calls = 0
    location = tmp_path / "ledger"

    first = Parallel(
        n_jobs=2,
        backend="threading",
        return_as="list",
        resumable=str(location),
    )([delayed(zero_value)(0), delayed(identity)(7)])
    assert first == [0, 7]
    assert zero_value.calls == 1

    second_ledger = ResumeLedger(location)
    report = second_ledger.report()
    assert report["statuses"] == {CONFIRMED: 2}
    zero_value_result = second_ledger.load(task_fingerprint((zero_value, (0,), {})))
    assert zero_value_result == 0

    second = Parallel(
        n_jobs=2,
        backend="threading",
        return_as="list",
        resumable=str(location),
    )([delayed(zero_value)(0), delayed(identity)(7)])
    assert second == [0, 7]
    assert zero_value.calls == 1


def test_failed_shard_does_not_discard_other_results_and_only_it_reruns(tmp_path):
    FAIL_BAD[:] = [2]
    FAIL_CALLS.clear()
    location = tmp_path / "ledger"

    first = Parallel(
        n_jobs=2,
        backend="threading",
        return_as="generator_unordered",
        resumable=str(location),
    )(delayed(flaky)(i) for i in range(5))

    results = []
    with pytest.raises(ResumeTaskError) as excinfo:
        for value in first:
            results.append(value)

    assert sorted(results) == [0, 1, 9, 16]
    assert FAIL_CALLS == [0, 1, 2, 3, 4]
    assert excinfo.value.report["statuses"][FAILED] == 1
    assert excinfo.value.report["statuses"][CONFIRMED] == 4
    assert excinfo.value.report["physical_records"] == 4

    FAIL_BAD.clear()
    second = Parallel(
        n_jobs=2,
        backend="threading",
        return_as="list",
        resumable=str(location),
    )(delayed(flaky)(i) for i in range(5))

    assert second == [0, 1, 4, 9, 16]
    assert FAIL_CALLS == [0, 1, 2, 3, 4, 2]


def test_task_level_failure_marks_worker_exit_differently(tmp_path):
    location = tmp_path / "ledger"
    ledger = ResumeLedger(location)
    task = delayed(identity)(1)
    fingerprint = task_fingerprint(task)
    ledger.prepare([task])

    ledger.mark_dispatched(fingerprint)
    ledger.record_failure(fingerprint, ValueError("boom"), kind="task")
    assert ledger.status_counts() == {FAILED: 1}

    ledger.mark_pending(fingerprint)
    ledger.mark_dispatched(fingerprint)
    ledger.record_failure(fingerprint, RuntimeError("worker died"), kind="worker")
    assert ledger.status_counts() == {UNCONFIRMED: 1}


def test_conflict_keeps_approved_value_and_is_queryable_by_group(tmp_path):
    location = tmp_path / "ledger"

    ledger = ResumeLedger(location)
    task = delayed(config_task)("same-fact")
    dispatch, _, _ = ledger.prepare([task], group="config")
    assert dispatch == [task]
    fingerprint = task_fingerprint(task)
    ledger.record_result(fingerprint, {"answer": 0})
    ledger.confirm(fingerprint)

    # A later recomputation disagrees with the approved fact.
    state = ledger.record_result(fingerprint, {"answer": 1})
    assert state == "conflict"
    approved = ledger.load(fingerprint)
    assert approved == {"answer": 0}

    report = ledger.report()
    assert report["complete"] is False
    assert report["groups"]["config"]["conflicts"] == 1
    conflicts = ledger.conflicts(group="config")
    assert len(conflicts) == 1
    assert conflicts[0]["approved_value_hash"] != conflicts[0]["candidate_value_hash"]
    assert ledger.conflicts(group="other") == []

    ledger.resolve_conflict(fingerprint, use="candidate")
    assert ledger.load(fingerprint) == {"answer": 1}
    assert ledger.report()["complete"] is True


def test_publish_requires_all_shards_and_preserves_previous_original(tmp_path):
    location = tmp_path / "ledger"
    output = tmp_path / "published.joblib"

    ledger = ResumeLedger(location)
    first = delayed(square)(2)
    second = delayed(square)(3)
    ledger.prepare([first, second])
    for task in (first, second):
        fingerprint = task_fingerprint(task)
        ledger.record_result(fingerprint, task[1][0] ** 2)
        ledger.confirm(fingerprint)

    manifest = ledger.publish(output)
    assert manifest["count"] == 2
    first_bytes = output.read_bytes()

    # New inventory is incomplete: publication must not overwrite the original.
    ledger2 = ResumeLedger(tmp_path / "ledger2")
    only = delayed(square)(4)
    ledger2.prepare([only])
    out2 = tmp_path / "published-2.joblib"
    out2.write_bytes(first_bytes)

    with pytest.raises(IncompleteResultsError):
        ledger2.publish(out2)
    assert out2.read_bytes() == first_bytes

    fingerprint = task_fingerprint(only)
    ledger2.record_result(fingerprint, 16)
    ledger2.confirm(fingerprint)
    ledger2.publish(out2)
    assert out2 != first_bytes


def test_reopen_recovers_computed_result_left_by_interrupted_process(tmp_path):
    location = tmp_path / "ledger"
    ledger = ResumeLedger(location)
    task = delayed(identity)("survives")
    fingerprint = task_fingerprint(task)
    ledger.prepare([task])
    ledger.mark_dispatched(fingerprint)
    ledger.record_result(fingerprint, "survives")

    # Simulate a crash between the atomic value write and the confirmation.
    ledger._conn.execute(
        "UPDATE tasks SET status = ?, confirmation = NULL WHERE fingerprint = ?",
        (COMPUTED, fingerprint),
    )
    ledger.close()

    reopened = ResumeLedger(location)
    assert reopened.report()["statuses"] == {COMPUTED: 1}
    dispatch, preloaded, _ = reopened.prepare([task])
    assert dispatch == []
    assert preloaded == ["survives"]
    assert reopened.report()["statuses"] == {CONFIRMED: 1}
    assert reopened.report()["recovered"] == 1


def test_publication_manifest_and_group_report(tmp_path):
    location = tmp_path / "ledger"
    output = tmp_path / "out.joblib"

    ledger = ResumeLedger(location)
    tasks = [delayed(identity)(i) for i in range(4)]
    dispatch, _, _ = ledger.prepare(tasks, group=lambda i: str(i // 2))
    for task in dispatch:
        fingerprint = task_fingerprint(task)
        ledger.record_result(fingerprint, task[1][0])
        ledger.confirm(fingerprint)

    manifest = ledger.publish(output)
    assert manifest["schema"] == "joblib.resume.publication/v1"
    assert manifest["count"] == 4
    assert manifest["report"]["groups"]["0"]["complete"] is True
    assert manifest["report"]["groups"]["1"]["complete"] is True
    assert (tmp_path / "out.joblib.manifest.json").exists()


@pytest.mark.skipif(
    not hasattr(multiprocessing, "get_context"), reason="needs multiprocessing"
)
def test_worker_exit_is_unconfirmed_and_restart_fills_missing_ranges(tmp_path):
    location = tmp_path / "ledger"
    script = """
import os
from joblib import Parallel, delayed

mode = {"exit": True}
calls = []

def task(x):
    calls.append(x)
    if mode["exit"] and x == 2:
        os._exit(17)
    return x * x

p = Parallel(n_jobs=2, backend="loky", return_as="list",
             resumable={location!r})
try:
    print(p(delayed(task)(i) for i in range(6)))
except Exception as exc:
    print(type(exc).__name__)
    print(p._resume_ledger.report()["statuses"])

mode["exit"] = False
calls.clear()
print("MARKER")
p2 = Parallel(n_jobs=2, backend="loky", return_as="list",
              resumable={location!r})
print(p2(delayed(task)(i) for i in range(6)))
print("calls", calls)
print(p2._resume_ledger.report()["statuses"])
"""
    script = script.replace("{location!r}", repr(str(location)))
    result = _run_in_subprocess(script, str(tmp_path))
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert "ResumeWorkerExitError" in lines[0], lines
    marker = next(i for i, line in enumerate(lines) if line == "MARKER")
    expected = [0, 1, 4, 9, 16, 25]
    values = eval(lines[marker + 1])
    assert values == expected
    calls = eval(lines[marker + 2].split(" ", 1)[1])
    # Each physical record observed after the restart came from a confirmed
    # value; the previously unconfirmed ranges were already persisted as
    # ``computed`` and are recovered without calling the task again.
    assert calls == []
    statuses = eval(lines[marker + 3])
    assert statuses == {"confirmed": 6}
