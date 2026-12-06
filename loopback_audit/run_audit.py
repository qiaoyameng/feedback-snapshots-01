"""End-to-end reproduction and diagnosis against the loopback double.

Run with the repository virtualenv:

    .venv/bin/python -m loopback_audit.run_audit

It does not import or modify anything inside the parsel package source; it
only uses the installed Parsel selector API and the local HTTP double.
"""

from __future__ import annotations

from .collector import Collector
from .evidence import (
    GROUND_TRUTH,
    REQUIRED_PAGES,
    classify_missing,
    compatibility,
    isolation_audit,
    literal_cursor_reconstruction,
    reason,
    scenario_a_receipts,
    scenario_a_requests,
    scenario_b_receipts,
    scenario_b_requests,
)
from .server import ServerThread
SEP = "=" * 78
THIN = "-" * 78


def title(text: str) -> None:
    print(f"\n{SEP}\n{text}\n{SEP}")


def page_label(key: tuple[str, int]) -> str:
    return f"{key[0]}:cursor={key[1]}"


def witness_parsed_successors(base_url: str, opener) -> None:
    title("见证 W1：Parsel 实测的真实后继（不看 cursor 字面）")
    collector = Collector(base_url, opener=opener)
    for region, keys in REQUIRED_PAGES.items():
        for key in keys:
            page = GROUND_TRUTH[key]
            url = base_url + (f"/{region}" if page.cursor == 0 else page.request_expr.replace("GET ", ""))
            record = collector.fetch(url)
            identity = record.identity()
            print(
                f"{page_label(key):16s} kind={identity.kind:4s} rows={len(identity.rows):d} "
                f"terminal={identity.terminal!s:5s} successor={identity.successor or '-'} "
                f"sha1={record.body_sha1[:10]}"
            )
    east0 = collector.records[0]
    west0 = collector.records[2]
    print(
        f"\n东区入口与西区入口货号字面相同: {east0.rows == west0.rows} ({east0.rows[0]} x3)"
    )
    print(f"但解析出的后继不同: {east0.successor}  vs  {west0.successor}")
    west17 = next(r for r in collector.records if r.region == "west" and r.cursor == 17)
    print(f"\n见证 W2：西区 17 是空列表但仍带后继 -> rows={west17.rows} successor={west17.successor}")


def witness_compatibility() -> None:
    title("见证 W5：相容对照表——同 cursor 不等于可共享")
    west17 = GROUND_TRUTH[("west", 17)]
    east17_token = [t for t in scenario_a_requests() if t.token == "Q-U17"][0]
    fake_east = type(east17_token)("X", "GET /east/page?cursor=17", 40, "east", 17)
    real_west = type(east17_token)("X", "GET /west/page?cursor=17", 10, "west", 17)
    for target in (fake_east, real_west):
        result = compatibility(west17, target)
        print(f"west:17 的响应能否服务 {target.known_address:28s} -> {result.compatible} ({result.reason})")


def print_interpretations(interps, header: str) -> None:
    print(f"\n{header}")
    for interp in interps:
        flag = "一致" if interp.consistent else "不可能"
        missing = ", ".join(sorted(page_label(k) for k in interp.missing_pages)) or "无"
        print(f"  [{flag}] {interp.name}")
        print(f"      缺页: {missing}")
        for violation in interp.violations:
            print(f"      违反: {violation}")
        for binding in interp.bindings:
            print(f"      绑定: {binding}")


def scenario_a(base_url: str, opener, server) -> None:
    title("场景 A：东/西混合请求记录 + 丢失一条关联")
    requests = scenario_a_requests()
    receipts = scenario_a_receipts()

    print("请求 token（Q-U17 的区域在接收线程丢失）:")
    for token in requests:
        print(f"  {token.token:7s} earliest={token.earliest:3d}  {token.known_address}")
    print("回执/摘要:")
    for receipt in receipts:
        print(
            f"  {receipt.token:4s} t={receipt.at:3d} kind={str(receipt.kind):4s} "
            f"rows={receipt.row_count} region={str(receipt.region):4s} shareable={receipt.shareable}  {receipt.note}"
        )

    print("\n" + THIN + "\n隔离维度审计（逐 token / 逐时间窗，各自都走不通）")
    for line in isolation_audit(requests, receipts):
        print("  " + line)

    interps = reason(requests, receipts)
    definite, partial, consistent, inconsistent = classify_missing(interps)
    print_interpretations(interps, "整体关联枚举（无确切来源时）")
    print(f"\n全体解释下肯定缺的页: {sorted(page_label(k) for k in definite)}")
    print(f"只在部分解释里缺的页: {sorted(page_label(k) for k in partial)}")

    literal = literal_cursor_reconstruction(requests)
    print_interpretations([literal], "反例：按 cursor 字面绑定/跨区共享")

    # Reproduce the actual HTTP traffic, including the lost request's true path.
    collector = Collector(base_url, opener=opener)
    collector.fetch(base_url + "/east")
    collector.fetch(base_url + "/west")
    collector.fetch_cursor("west", 17)
    collector.fetch_cursor("west", 17)
    definitive_record = collector.fetch_cursor("east", 17)  # the association that was lost
    print("\n" + THIN)
    print("见证 W3：替身服务端请求日志（确切响应来源，含丢失关联的真实路径）")
    for logged in server.request_log:
        print(f"  服务端日志 #{logged.seq} {logged.method} {logged.path}?{logged.query}")
    print(f"  最后一条日志 path={definitive_record.url} region={definitive_record.region} "
          f"sha1={definitive_record.body_sha1[:10]}  -> Q-U17 实为 east:17")

    pinned = reason(requests, receipts, definitive_source={"Q-U17": ("east", 17)})
    print_interpretations(pinned, "注入确切来源后重新推理")
    pinned_def, pinned_part, pinned_consistent, _ = classify_missing(pinned)
    print(f"\n收敛后肯定缺的页: {sorted(page_label(k) for k in pinned_def)}")
    print(
        f"只在不可能解释里缺的页: {sorted(page_label(k) for k in pinned_part)}"
        "（确切来源已把该解释判死，实际不缺）"
    )
    print("结论：west:18 在所有一致解释中都缺（西区 17 的后继从未被请求）；"
          "east:17 仅凭摘要有歧义，确切来源消除歧义。")


def scenario_b(base_url: str, opener, server) -> None:
    title("场景 B：同形批次——大量确认与同页重发")
    requests = scenario_b_requests()
    receipts = scenario_b_receipts()

    # Server-side resend mode: every west:17 request is re-served once more on
    # the next request, producing fresh request sequences with identical bodies.
    server.reset_logs()
    server.enable_resend()
    collector = Collector(base_url, opener=opener)
    collector.fetch(base_url + "/east")
    collector.fetch(base_url + "/west")
    sha1s: list[str] = []
    for _ in range(3):
        record = collector.fetch_cursor("west", 17)
        sha1s.append(record.body_sha1)
    collector.fetch_cursor("east", 17)
    print(
        f"见证 W7：服务端重发模式记录 {len(server.resend_log)} 次同页重发，"
        f"重发请求序号 {[rec.seq for rec in server.resend_log]}（部分签收可在同一页重发）"
    )
    server.resend_mode = False

    print("见证 W4：west:17 三次重发响应体指纹", sha1s, "全部相同 =", len(set(sha1s)) == 1)
    east17 = next(r for r in collector.records if r.region == "east" and r.cursor == 17)
    west17 = next(r for r in collector.records if r.region == "west" and r.cursor == 17)
    print(f"同 cursor=17 但 east 与 west 指纹不同: {east17.body_sha1[:10]} != {west17.body_sha1[:10]}")

    shared = collector.fetch_cursor("west", 17, allow_shared=True)
    print(f"见证 W6：可共享回执命中缓存、不产生新请求 -> parser_expr 标记: {shared.parser_expr.endswith('[shared, no new request]')}")

    interps = reason(requests, receipts)
    definite, partial, consistent, _ = classify_missing(interps)
    print_interpretations(interps, "整体关联枚举")
    print("\n重发/确认如何缩小歧义:")
    print("  三条 west:17 部分签收(B-R3a/b/c)只可能匹配 html 空列表页；")
    print("  B-R2 是 xml 且含东区独有货号，只能绑 east:17；")
    print("  因此 B-U17 若判成 west:17，B-R2 无请求可绑 -> 该解释不可能。")
    print(f"全体解释下肯定缺的页: {sorted(page_label(k) for k in definite)}")
    print(f"只在部分解释里缺的页: {sorted(page_label(k) for k in partial)}")

    pinned = reason(requests, receipts, definitive_source={"B-U17": ("east", 17)})
    pinned_def, pinned_part, _, _ = classify_missing(pinned)
    print(f"注入服务端日志后: 肯定缺 {sorted(page_label(k) for k in pinned_def)}; "
          f"部分缺 {sorted(page_label(k) for k in pinned_part)}")


def main() -> None:
    with ServerThread() as server:
        base_url = server.base_url()
        opener = server.opener()
        print(f"回环替身已启动（进程内 HTTP 回环）: {base_url}")
        witness_parsed_successors(base_url, opener)
        witness_compatibility()
        scenario_a(base_url, opener, server)
        scenario_b(base_url, opener, server)
        title("诊断小结")
        print("1. 续页只能由 Parsel 解析决定：东区 XML //next/@href、西区 HTML form.pager。")
        print("2. 两个入口三行同字但后继分别是 /east|/west/page?cursor=17；west:17 空页仍指向 18。")
        print("3. 错绑起点：把 cursor=17 当字面键、让 west 的 html 空页响应去覆盖 east:17。")
        print("4. 肯定缺页 west:18（无任何解释能产生它）；east:17 仅在丢失关联的错误解释里缺。")
        print("5. 可补的确切接收记录：服务端请求日志中 Q-U17/B-U17 的真实路径 east:17（含 xml 指纹）。")


if __name__ == "__main__":
    main()
