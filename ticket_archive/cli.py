"""Small command-line surface for importing tickets and reading releases."""

from __future__ import annotations

import argparse
import csv
import io
import json
import sys
from pathlib import Path
from typing import Any

from .archive import Archive, TicketError
from .model import TicketForm
from .render import render_csv, render_rows


def _load_forms(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".csv":
        return list(csv.DictReader(io.StringIO(text)))
    data = json.loads(text)
    if isinstance(data, dict):
        data = data.get("forms", [data])
    return list(data)


def _print(value: Any) -> None:
    json.dump(value, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if hasattr(value, "value") and isinstance(value.value, str):
        return value.value
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ticket-archive")
    parser.add_argument(
        "--store", type=Path, help="optional JSONL event log to persist imports"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    imp = sub.add_parser("import", help="import forms from JSON or CSV")
    imp.add_argument("path", type=Path)
    imp.add_argument("--release", action="store_true", help="release after import")
    imp.add_argument("--label", help="label for the released version")

    rel = sub.add_parser("release", help="release the current read")
    rel.add_argument("--label")

    show = sub.add_parser("show", help="show a released version")
    show.add_argument("--version", type=int)
    show.add_argument("--lang", choices=("en", "zh"), default="zh")
    show.add_argument("--csv", action="store_true")

    find = sub.add_parser("find", help="find occurrences")
    find.add_argument("--activity")
    find.add_argument("--run-no")
    find.add_argument("--origin-no")
    find.add_argument("--start-batch")
    find.add_argument("--device")

    form = sub.add_parser("form", help="show one form record")
    form.add_argument("form_no")

    return parser


def _append_store(path: Path, items: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for item in items:
            handle.write(json.dumps(item, ensure_ascii=False) + "\n")


def _append_release(path: Path, label: str | None) -> None:
    _append_store(path, [{"$release": True, "label": label}])


def _replay_store(archive: Archive, path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        if item.get("$release"):
            archive.release(item.get("label"))
        else:
            archive.import_form(TicketForm.from_mapping(item))


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    archive = Archive()
    if args.store:
        _replay_store(archive, args.store)

    try:
        if args.command == "import":
            forms = _load_forms(args.path)
            results = archive.import_many(
                TicketForm.from_mapping(form) for form in forms
            )
            if args.store:
                _append_store(
                    args.store,
                    [
                        dict(form)
                        for form, result in zip(forms, results, strict=True)
                        if not result.duplicate
                    ],
                )
            if args.release:
                if args.store:
                    _append_release(args.store, args.label)
                release = archive.release(args.label)
                _print(
                    {
                        "imports": [_jsonable(result.__dict__) for result in results],
                        "release": release.version,
                        "total": release.total,
                        "rows": render_rows(release, labels="zh"),
                        "pending": list(release.pending_form_nos),
                    }
                )
            else:
                _print(
                    {
                        "imports": [
                            {
                                "form_no": result.form_no,
                                "status": result.status.value,
                                "reason": result.reason,
                                "duplicate": result.duplicate,
                            }
                            for result in results
                        ]
                    }
                )
            return 0

        if args.command == "release":
            if args.store:
                _append_release(args.store, args.label)
            release = archive.release(args.label)
            _print(
                {
                    "version": release.version,
                    "total": release.total,
                    "rows": render_rows(release, labels="zh"),
                    "pending": list(release.pending_form_nos),
                }
            )
            return 0

        if args.command == "show":
            release = (
                archive.release_at(args.version)
                if args.version is not None
                else archive.current()
            )
            if args.csv:
                sys.stdout.write(render_csv(release, labels=args.lang))
            else:
                _print(
                    {
                        "version": release.version,
                        "total": release.total,
                        "rows": render_rows(release, labels=args.lang),
                        "pending": list(release.pending_form_nos),
                    }
                )
            return 0

        if args.command == "find":
            matches = archive.find(
                activity=args.activity,
                run_no=args.run_no,
                origin_no=args.origin_no,
                start_batch=args.start_batch,
                device=args.device,
            )
            _print(
                [
                    {
                        "origin_no": match.origin_no,
                        "activity": match.activity,
                        "run_no": match.run_no,
                        "start_batch": match.start_batch,
                        "device": match.device,
                        "baseline_value": match.baseline_value,
                        "current_value": match.current_value,
                        "forms": [
                            {
                                "form_no": record.form_no,
                                "kind": record.kind.value,
                                "status": record.status.value,
                                "reason": record.reason,
                            }
                            for record in match.forms
                        ],
                    }
                    for match in matches
                ]
            )
            return 0

        if args.command == "form":
            record = archive.form(args.form_no)
            _print(
                {
                    "form_no": record.form_no,
                    "kind": record.kind.value,
                    "status": record.status.value,
                    "reason": record.reason,
                    "targets": list(record.form.targets),
                    "value": record.form.value,
                }
            )
            return 0
    except TicketError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
