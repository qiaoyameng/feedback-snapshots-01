"""JSON command-line interface for the trial ledger.

Every command prints a single JSON object to stdout. Domain gate/validation
errors print an ``ok: false`` JSON payload and exit with code 2; the
``verify`` command exits 1 when any acceptance check fails.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Callable, Sequence

from .errors import SignoffRequiredError, TrialLedgerError
from .scenario import run_scenario
from .service import TrialLedger
from .store import DEFAULT_DB_PATH, REQUIRED_AREAS, TRIAL_NAME


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _loads_json_arg(value: str | None, default: Any) -> Any:
    if value is None:
        return default
    return json.loads(value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="trial-ledger",
        description="Trial calculation and sign-off-gated formal publication ledger",
    )
    parser.add_argument(
        "--db",
        default=None,
        help=f"SQLite database path (default: $TRIAL_LEDGER_DB or {DEFAULT_DB_PATH})",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create/upgrade the database schema")

    sub.add_parser("seed", help="seed the GSB1109-PERSONAL-63106 narrative initial state")

    p_receive = sub.add_parser("receive-input", help="store immutable received input lines")
    p_receive.add_argument("--cycle", required=True)
    p_receive.add_argument("--area", required=True)
    p_receive.add_argument("--input-id", default=None)
    p_receive.add_argument(
        "--lines-json",
        required=True,
        help='JSON array of integers or line objects, e.g. \'[{"amount":3}]\'',
    )
    p_receive.add_argument("--source-kind", default="received")
    p_receive.add_argument("--source-ref", default=None)
    p_receive.add_argument("--received-at", default=None)
    p_receive.add_argument("--note", default=None)

    p_start = sub.add_parser("start-trial", help="start a named trial run")
    p_start.add_argument("--name", default=TRIAL_NAME)
    p_start.add_argument("--cycle", required=True)
    p_start.add_argument("--run-id", default=None)
    p_start.add_argument("--pid", type=int, default=None)
    p_start.add_argument("--created-at", default=None)
    p_start.add_argument("--note", default=None)

    p_complete = sub.add_parser("complete-trial", help="complete a started trial run")
    p_complete.add_argument("--run-id", required=True)
    p_complete.add_argument(
        "--spec-json",
        required=True,
        help='JSON object mapping area to {"input_id": ..., "check": true}',
    )
    p_complete.add_argument("--completed-at", default=None)

    p_run = sub.add_parser("run-trial", help="start and complete a trial in one call")
    p_run.add_argument("--name", default=TRIAL_NAME)
    p_run.add_argument("--cycle", required=True)
    p_run.add_argument("--run-id", default=None)
    p_run.add_argument("--spec-json", required=True)
    p_run.add_argument("--created-at", default=None)
    p_run.add_argument("--completed-at", default=None)

    p_list = sub.add_parser("trials", help="list trial runs (same name kept distinct)")
    p_list.add_argument("--name", default=None)
    p_list.add_argument("--cycle", default=None)

    p_inputs = sub.add_parser("inputs", help="list received input bundles/areas")
    p_inputs.add_argument("--cycle", default=None)
    p_inputs.add_argument("--area", default=None)

    p_view = sub.add_parser("view", help="night-analysis reader view with confirmation state")
    p_view.add_argument("--cycle", required=True)
    p_view.add_argument("--name", default=TRIAL_NAME)

    p_check = sub.add_parser("check", help="verify an input fingerprint (reuses prior check)")
    p_check.add_argument("--cycle", required=True)
    p_check.add_argument("--area", required=True)
    p_check.add_argument("--input-id", required=True)
    p_check.add_argument("--checker", default="night-checker")
    p_check.add_argument("--checked-at", default=None)
    p_check.add_argument("--run-id", default=None)

    p_sign = sub.add_parser("sign", help="record an authoritative area sign-off")
    p_sign.add_argument("--cycle", required=True)
    p_sign.add_argument("--area", required=True)
    p_sign.add_argument("--value", type=int, required=True)
    p_sign.add_argument("--input-id", required=True)
    p_sign.add_argument("--signoff-id", default=None)
    p_sign.add_argument("--document-no", default=None)
    p_sign.add_argument("--by", dest="signed_by", required=True)
    p_sign.add_argument("--signed-at", default=None)
    p_sign.add_argument("--note", default=None)

    p_publish = sub.add_parser("publish", help="publish the formal edition once all areas sign")
    p_publish.add_argument("--cycle", required=True)
    p_publish.add_argument("--areas", default=",".join(REQUIRED_AREAS))
    p_publish.add_argument("--by", dest="published_by", default="formal-job")
    p_publish.add_argument("--at", default=None)

    p_job = sub.add_parser("formal-job", help="run the formal job guard/publish flow")
    p_job.add_argument("--cycle", required=True)
    p_job.add_argument("--job-id", default=None)
    p_job.add_argument("--areas", default=",".join(REQUIRED_AREAS))

    p_recover = sub.add_parser("recover", help="resume after interruption (reuse A, complete B)")
    p_recover.add_argument("--cycle", required=True)
    p_recover.add_argument("--areas", default=",".join(REQUIRED_AREAS))
    p_recover.add_argument("--at", default=None)

    p_formal = sub.add_parser("formal", help="show current formal publication or full history")
    p_formal.add_argument("--history", action="store_true")

    p_artifacts = sub.add_parser("artifacts", help="list issued artifacts")
    p_artifacts.add_argument("--kind", default=None)
    p_artifacts.add_argument("--cycle", default=None)

    p_trace = sub.add_parser("trace", help="trace an artifact/output back to its inputs")
    p_trace.add_argument("--artifact", default=None)
    p_trace.add_argument("--release", type=int, default=None)
    p_trace.add_argument("--trial-run", default=None)
    p_trace.add_argument("--area", default=None)

    sub.add_parser("verify", help="run read-only acceptance checks")
    sub.add_parser("operations", help="show the audit operation log")
    p_ops = sub.choices["operations"]
    p_ops.add_argument("--kind", default=None)
    p_ops.add_argument("--limit", type=int, default=200)

    p_scenario = sub.add_parser("scenario", help="run the full 6 -> 8 narrative scenario")
    p_scenario.add_argument("--db", dest="scenario_db", default=None)
    p_scenario.add_argument("--out", dest="scenario_out", default=None)
    p_scenario.add_argument("--workdir", dest="scenario_workdir", default=None)

    return parser


def _db_path(args: argparse.Namespace) -> str:
    import os

    return args.db or os.environ.get("TRIAL_LEDGER_DB") or DEFAULT_DB_PATH


def _areas(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def _dispatch(args: argparse.Namespace, ledger: TrialLedger) -> Any:
    command = args.command

    if command == "init":
        return {"ok": True, "db_path": ledger.db_path, "schema": "initialized"}

    if command == "seed":
        from .scenario import seed_initial_state

        return {"ok": True, "seed": seed_initial_state(ledger)}

    if command == "receive-input":
        return {
            "ok": True,
            "input": ledger.receive_input(
                args.cycle,
                args.area,
                _loads_json_arg(args.lines_json, []),
                input_id=args.input_id,
                source_kind=args.source_kind,
                source_ref=args.source_ref,
                received_at=args.received_at,
                note=args.note,
            ),
        }

    if command == "start-trial":
        return {"ok": True, "run": ledger.start_trial(
            args.name, args.cycle, run_id=args.run_id, pid=args.pid,
            note=args.note, created_at=args.created_at,
        )}

    if command == "complete-trial":
        return {"ok": True, "run": ledger.complete_trial(
            args.run_id, _loads_json_arg(args.spec_json, {}),
            completed_at=args.completed_at,
        )}

    if command == "run-trial":
        return {"ok": True, "run": ledger.run_trial(
            args.name, args.cycle, _loads_json_arg(args.spec_json, {}),
            run_id=args.run_id, created_at=args.created_at,
            completed_at=args.completed_at,
        )}

    if command == "trials":
        return {"ok": True, "runs": ledger.list_trial_runs(
            name=args.name, cycle_id=args.cycle,
        )}

    if command == "inputs":
        return {"ok": True, "inputs": ledger.list_inputs(
            cycle_id=args.cycle, area_code=args.area,
        )}

    if command == "view":
        return {"ok": True, "view": ledger.night_view(args.cycle, name=args.name)}

    if command == "check":
        return {"ok": True, "check": ledger.record_check(
            args.cycle, args.area, args.input_id, checker=args.checker,
            checked_at=args.checked_at, run_id=args.run_id,
        )}

    if command == "sign":
        return {"ok": True, "signoff": ledger.sign_area(
            args.cycle, args.area, args.value, signed_by=args.signed_by,
            input_id=args.input_id, signoff_id=args.signoff_id,
            document_no=args.document_no, signed_at=args.signed_at, note=args.note,
        )}

    if command == "publish":
        release = ledger.publish_formal(
            args.cycle,
            published_by=args.published_by,
            published_at=args.at,
            required_areas=_areas(args.areas),
        )
        return {"ok": True, "release": release}

    if command == "formal-job":
        return {"ok": True, "job": ledger.run_formal_job(
            args.cycle, job_id=args.job_id,
            required_areas=_areas(args.areas),
        )}

    if command == "recover":
        return {"ok": True, "recovery": ledger.recover(
            args.cycle, required_areas=_areas(args.areas), at=args.at,
        )}

    if command == "formal":
        if args.history:
            return {"ok": True, "history": ledger.formal_history(),
                    "transitions": ledger.formal_transitions()}
        return {"ok": True, "current": ledger.current_formal(),
                "history": ledger.formal_history()}

    if command == "artifacts":
        return {"ok": True, "artifacts": ledger.list_artifacts(
            artifact_kind=args.kind, cycle_id=args.cycle,
        )}

    if command == "trace":
        if args.artifact:
            return {"ok": True, "trace": ledger.trace_artifact(args.artifact)}
        if args.release is not None:
            return {"ok": True, "trace": ledger.trace_formal_release(args.release)}
        if args.trial_run and args.area:
            return {
                "ok": True,
                "trace": ledger.trace_trial_result(args.trial_run, args.area),
            }
        raise TrialLedgerError(
            "trace requires --artifact, --release, or --trial-run with --area"
        )

    if command == "verify":
        checks = ledger.verify()
        return {"ok": all(check["passed"] for check in checks), "checks": checks}

    if command == "operations":
        return {"ok": True, "operations": ledger.operations(
            op_kind=args.kind, limit=args.limit
        )}

    if command == "scenario":
        summary = run_scenario(
            db_path=args.scenario_db,
            out_dir=args.scenario_out,
            workdir=args.scenario_workdir,
        )
        return summary

    raise TrialLedgerError(f"unknown command: {command}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "scenario":
        summary = run_scenario(
            db_path=args.scenario_db,
            out_dir=args.scenario_out,
            workdir=args.scenario_workdir,
        )
        _print_json(summary)
        return 0 if summary["ok"] else 1

    db_path = _db_path(args)
    ledger = TrialLedger(db_path)
    try:
        payload = _dispatch(args, ledger)
        _print_json(payload)
        if args.command == "verify" and not payload.get("ok"):
            return 1
        return 0
    except SignoffRequiredError as exc:
        _print_json(
            {
                "ok": False,
                "error": {
                    "type": "SignoffRequiredError",
                    "message": str(exc),
                    "cycle_id": exc.cycle_id,
                    "missing": exc.missing,
                },
            }
        )
        return 2
    except TrialLedgerError as exc:
        _print_json(
            {"ok": False, "error": {"type": type(exc).__name__, "message": str(exc)}}
        )
        return 2
    except (json.JSONDecodeError, ValueError) as exc:
        _print_json(
            {"ok": False, "error": {"type": "ValidationError", "message": str(exc)}}
        )
        return 2
    finally:
        ledger.close()


if __name__ == "__main__":
    sys.exit(main())
