"""Re-runnable CLI: collect, inspect, resume, and render recovery requests."""

from __future__ import absolute_import, division, unicode_literals

import argparse
import json
import os
import sys

from .collector import Collector, plan_recovery
from .model import (
    CONFIRMED,
    classify_response,
    parse_part,
    scan_page,
)
from .scenario import REGISTRY, build_transport, routes


def _write_json(path, payload):
    directory = os.path.dirname(os.path.abspath(path))
    if directory and not os.path.isdir(directory):
        os.makedirs(directory)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")


def _load_state(path):
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _attempt_count(state, response_purpose=None):
    total = 0
    for url, slot in state.get("requests", {}).items():
        if not isinstance(slot, dict) or "attempts" not in slot:
            continue
        for attempt in slot["attempts"]:
            if response_purpose is None or attempt["purpose"] == response_purpose:
                total += 1
    return total


def diagnostic_payload(state):
    """One row per expected continuation, with page/check/receipt evidence."""
    rows = []
    for book in sorted(state["books"]):
        entry = state["books"][book]
        url = entry["confirmed_url"] or (
            entry["candidates"][0]["href"] if entry["candidates"] else None
        )
        attempts = []
        if url:
            attempts = state["requests"].get(url, {}).get("attempts", [])
        rows.append({
            "book": book,
            "expected_page": entry["expected_page"],
            "url": url,
            "state": entry["state"],
            "reason": entry["reason"],
            "attempts": [
                {
                    "attempt": attempt["attempt"],
                    "purpose": attempt["purpose"],
                    "fixture_id": attempt["fixture_id"],
                    "status": attempt["status"],
                }
                for attempt in attempts
            ],
            "declared_books": [
                book_name
                for attempt in attempts
                for book_name in _declared_books(attempt)
            ],
            "publication": state["publications"].get(book),
        })
    return {"books": rows}


def _declared_books(attempt):
    return attempt.get("classification", {}).get("declared_books", [])


def evidence_for(state, book):
    entry = state["books"][book]
    url = entry["confirmed_url"] or (
        entry["candidates"][0]["href"] if entry["candidates"] else None
    )
    home = entry["home_url"]
    home_attempt = state["requests"].get(home, {}).get("attempts", [{}])[0]
    page_audit = [
        item for item in state["audit"]
        if item["kind"] == "page" and item.get("book") == book
    ]
    continuation = []
    if url:
        continuation = state["requests"].get(url, {}).get("attempts", [])
    return {
        "book": book,
        "home_url": home,
        "home_fixture": home_attempt.get("fixture_id"),
        "home_warnings": [
            warning for audit in page_audit
            for warning in audit.get("scan", {}).get("warnings", [])
        ],
        "home_registered_links": [
            link for audit in page_audit
            for link in audit.get("scan", {}).get("registered_links", [])
        ],
        "home_unregistered_links": [
            link for audit in page_audit
            for link in audit.get("scan", {}).get("unregistered_links", [])
        ],
        "continuation_url": url,
        "continuation_attempts": continuation,
    }


def recovery_sheet(state):
    rows = []
    for item in state.get("_plan", []):
        book = item["book"]
        entry = state["books"][book]
        rows.append({
            "book": book,
            "state": item["state"],
            "action": item["action"],
            "request_url": item["candidate_urls"][0] if item["candidate_urls"] else None,
            "expected": {
                "selector": 'section[data-book="%s"]' % book,
                "data-page": str(entry["page"]),
                "data-total": ">= 0 (0 is a valid empty part)",
                "signature": "required on non-empty items and manifest",
            },
            "already_confirmed_books": [
                name for name, other in sorted(state["books"].items())
                if other["state"] == CONFIRMED
            ],
            "publish_on_success": item["action"] == "retry_candidate",
            "evidence": entry["reason"],
        })
    return {"requests": rows}


def render_recovery_sheet(state, plan):
    lines = ["恢复请求单（重开时只补未确认续页）", ""]
    confirmed = sorted(
        book for book, entry in state["books"].items()
        if entry["state"] == CONFIRMED
    )
    lines.append("已确认、不再请求、不再发布: %s" % (
        ", ".join(confirmed) or "(none)"))
    for index, item in enumerate(plan, 1):
        entry = state["books"][item["book"]]
        lines.append("")
        lines.append("请求 %s) 分册 %s  状态 %s  动作 %s" % (
            index, item["book"], item["state"], item["action"]))
        lines.append("    URL: %s" % (item["candidate_urls"][0] if item["candidate_urls"] else "-"))
        lines.append("    期望: section[data-book=\"%s\"] data-page=%s data-total>=0" % (
            item["book"], entry["page"]))
        lines.append("    证据: %s" % item["reason"])
        if item["action"] == "verify_coverage":
            lines.append("    约束: 不做盲重取；须由来源侧补充/重发覆盖 %s 的响应" % item["book"])
            lines.append("    成功条件: 响应声明 %s 且签名/页数校验通过后才发布" % item["book"])
        else:
            lines.append("    成功条件: API 返回声明 %s 的合法零件；total=0 即合法空件" % item["book"])
    lines.append("")
    lines.append("实际请求总数: 首页 %s + 续页 %s + 恢复 %s = %s" % (
        _attempt_count(state, "home"),
        _attempt_count(state, "continuation"),
        _attempt_count(state, "recovery"),
        _attempt_count(state),
    ))
    return "\n".join(lines)


def render_text(state, plan):
    lines = []
    lines.append("离线分册采集核对")
    lines.append("=" * 22)
    for book in sorted(state["books"]):
        entry = state["books"][book]
        lines.append("[%s] 期望 %s  状态 %s" % (
            book, entry["expected_page"], entry["state"]))
        if entry["confirmed_url"]:
            lines.append("    已确认来源 %s" % entry["confirmed_url"])
        if entry["reason"]:
            lines.append("    原因 %s" % entry["reason"])
        attempts = state["requests"].get(
            entry["confirmed_url"] or "", {}
        ).get("attempts", [])
        for attempt in attempts:
            declared = attempt.get("classification", {}).get("declared_books", [])
            lines.append("    回执 #%s %s fixture=%s HTTP=%s 声明=%s" % (
                attempt["attempt"], attempt["purpose"], attempt["fixture_id"],
                attempt["status"], ",".join(declared) or "-"))
    lines.append("")
    lines.append("已发布 %s" % ", ".join(
        sorted(state["publications"]) or ["(none)"]))
    lines.append("实际请求数 %s" % _attempt_count(state))
    lines.append("恢复请求 %s" % len(plan))
    for item in plan:
        lines.append("  - %s %s %s" % (
            item["book"], item["action"], item["reason"]))
    return "\n".join(lines)


def run_initial(state_path, artifact_dir):
    transport = build_transport()
    collector = Collector(REGISTRY, transport)
    collector.collect_initial()
    collector.save(state_path)
    state = _load_state(state_path)
    _write_json(
        os.path.join(artifact_dir, "initial-check.json"),
        {
            "summary": collector.summary(),
            "diagnostics": diagnostic_payload(state),
            "evidence": {book: evidence_for(state, book)
                         for book in sorted(state["books"])},
        },
    )
    plan = collector.plan_recovery()
    _write_json(
        os.path.join(artifact_dir, "recovery-sheet.json"),
        recovery_sheet(dict(state, _plan=plan)),
    )
    print(render_text(state, plan))
    print()
    print(render_recovery_sheet(state, plan))
    return collector


def run_resume(state_path, artifact_dir):
    if not os.path.exists(state_path):
        raise SystemExit("missing state: %s (run `initial` first)" % state_path)
    before = _load_state(state_path)
    request_total_before = _attempt_count(before)
    publications_before = json.loads(
        json.dumps(before["publications"], sort_keys=True, ensure_ascii=False)
    )
    confirmed_before = sorted(
        book for book, entry in before["books"].items()
        if entry["state"] == CONFIRMED
    )

    collector = Collector.load(
        REGISTRY, build_transport(before.get("requests", {}).get("cursors", {})),
        state_path,
    )
    collector.state["_plan"] = plan_recovery(collector)
    collector.resume()
    collector.save(state_path)

    after = _load_state(state_path)
    request_total_after = _attempt_count(after)
    preserved = {}
    for book in confirmed_before:
        preserved[book] = (
            publications_before.get(book) == after["publications"].get(book)
            and before["requests"].get(
                before["books"][book].get("confirmed_url"), {}
            ).get("attempts") == after["requests"].get(
                after["books"][book].get("confirmed_url"), {}
            ).get("attempts")
        )
    _write_json(
        os.path.join(artifact_dir, "resume-check.json"),
        {
            "summary": collector.summary(),
            "diagnostics": diagnostic_payload(after),
            "evidence": {book: evidence_for(after, book)
                         for book in sorted(after["books"])},
            "invariants": {
                "confirmed_before": confirmed_before,
                "confirmed_publications_unchanged": all(preserved.values()),
                "per_book_preserved": preserved,
                "request_total_before": request_total_before,
                "request_total_after": request_total_after,
                "recovery_request_count": collector.state["recovery_requests"],
            },
        },
    )
    plan = collector.plan_recovery()
    _write_json(
        os.path.join(artifact_dir, "recovery-sheet-after.json"),
        recovery_sheet(dict(after, _plan=plan)),
    )
    print(render_text(after, plan))
    print()
    print(render_recovery_sheet(after, plan))
    return collector


def run_pages():
    from .scenario import A_HOME_BODY, B_EMPTY_PART_BODY, B_PLACEHOLDER_BODY

    rows = []
    for fixture_id, body in (
        ("home-a-1", A_HOME_BODY),
        ("b-cont-1", B_PLACEHOLDER_BODY),
        ("b-cont-2", B_EMPTY_PART_BODY),
    ):
        scan = scan_page(body)
        classification = classify_response(200, body)
        rows.append({
            "fixture_id": fixture_id,
            "scan": scan.to_dict(),
            "classification": classification.to_dict(),
        })
    return {"pages": rows}


def run_verify():
    checks = []
    routes_map = routes()
    for url, responses in sorted(routes_map.items()):
        for index, response in enumerate(responses, 1):
            parsed = parse_part(response.body)
            checks.append({
                "url": url,
                "fixture_id": response.fixture_id,
                "status": response.status,
                "title": parsed.title,
                "declared_books": list(parsed.declared_books),
                "parts": [part.to_dict() for part in parsed.parts],
            })
    return {"fixtures": checks}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", default="artifacts/state.json")
    parser.add_argument("--artifacts", default="artifacts")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("initial", help="run the first collection")
    sub.add_parser("resume", help="apply recovery without touching confirmed parts")
    sub.add_parser("verify", help="dump contract-level fixture verification")
    sub.add_parser("pages", help="show page-scan and classification evidence")
    args = parser.parse_args(argv)

    command = args.command or "initial"
    if command == "initial":
        run_initial(args.state, args.artifacts)
    elif command == "resume":
        run_resume(args.state, args.artifacts)
    elif command == "pages":
        print(json.dumps(run_pages(), ensure_ascii=False, indent=2, sort_keys=True))
    elif command == "verify":
        print(json.dumps(run_verify(), ensure_ascii=False, indent=2, sort_keys=True))
    else:
        parser.error("unknown command %r" % command)
    return 0


if __name__ == "__main__":
    sys.exit(main())
