"""Datasette 插件：工单时效诊断台。

提供两个路由：

* ``/workorder``      服务端渲染的版本对照诊断页（迟签 / 被排除在途 / 真正已结）
* ``/workorder/api``  同一数据的 JSON 接口，供探针或外部复核调用

插件只读取诊断库的物化快照与视图，不做任何写入；旧版本快照的不可变性
由构建/复查流程与 release_manifest 摘要保证。
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from urllib.parse import quote

from datasette import hookimpl
from datasette.utils.asgi import Response

DB_NAME = "workorder_diagnostic"
METADATA_PATH = Path(__file__).resolve().parent.parent / "metadata.json"
HEADLINE_ORDERS = ("WO-20261201-007", "WO-20261201-014")

STATE_STYLE = {
    "TRUE_CLOSED": ("#1a7f37", "#e6f4ea", "真正已结"),
    "CLOSED_PENDING_AUDIT": ("#9a6700", "#fff8e1", "已办结待审核"),
    "IN_TRANSIT": ("#0969da", "#ddf4ff", "在途"),
    "RECEIVED": ("#57606a", "#f0f3f6", "已接收"),
    "NOT_OPENED": ("#8250df", "#fbefff", "截止后接收"),
}


def _database(datasette):
    try:
        return datasette.get_database(DB_NAME)
    except Exception:  # pragma: no cover - 兜底用于直接挂载其它库
        return next(iter(datasette.databases.values()))


async def _rows(db, sql: str, params: dict | None = None) -> list[dict]:
    result = await db.execute(sql, params or {})
    return [dict(row) for row in result.rows]


def esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def ticket_link(ticket_id: str) -> str:
    return (
        f'<a href="/{DB_NAME}/tickets/{quote(ticket_id)}" '
        f'title="查看票证 {esc(ticket_id)}">{esc(ticket_id)}</a>'
    )


def ticket_list(value: str | None) -> str:
    if not value:
        return "<span class='muted'>—</span>"
    try:
        ids = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return esc(value)
    return "<span class='tickets'>" + " ".join(ticket_link(tid) for tid in ids) + "</span>"


def state_badge(state: str | None, label: str | None = None) -> str:
    color, bg, default_label = STATE_STYLE.get(state or "", ("#57606a", "#f0f3f6", state or ""))
    text = label or default_label
    return (
        f'<span class="badge" style="color:{color};background:{bg};'
        f'border:1px solid {color}33">{esc(text)}</span>'
    )


def minutes(value) -> str:
    if value is None:
        return "—"
    return f"{value} 分钟"


def _table(headers: list[str], body_rows: list[str]) -> str:
    head = "".join(f"<th>{esc(h)}</th>" for h in headers)
    body = "\n".join(f"<tr>{row}</tr>" for row in body_rows)
    return (
        f'<table class="grid"><thead><tr>{head}</tr></thead>'
        f"<tbody>{body}</tbody></table>"
    )


async def _payload(datasette, selected: str | None) -> dict:
    db = _database(datasette)
    releases = await _rows(
        db,
        "SELECT release_id, release_code, label, kind, period, "
        "business_cutoff_at, evidence_cutoff_at, signed_at, supplement_of, note "
        "FROM releases ORDER BY business_cutoff_at, evidence_cutoff_at",
    )
    if not selected or not any(r["release_id"] == selected for r in releases):
        selected = releases[0]["release_id"] if releases else None

    summary = None
    board = []
    segments = []
    late = []
    excluded = []
    closed = []
    compare_a = []
    if selected:
        summary_rows = await _rows(
            db, "SELECT * FROM snap_release_metrics WHERE release_id=:r", {"r": selected}
        )
        summary = summary_rows[0] if summary_rows else None
        board = await _rows(
            db,
            "SELECT * FROM v_release_board WHERE release_id=:r "
            "AND order_id IN ('WO-20261201-007','WO-20261201-014')",
            {"r": selected},
        )
        segments = await _rows(
            db,
            "SELECT * FROM v_release_segments WHERE release_id=:r "
            "AND order_id IN ('WO-20261201-007','WO-20261201-014') ORDER BY order_id, seq",
            {"r": selected},
        )
        late = await _rows(
            db, "SELECT * FROM v_late_tickets WHERE release_id=:r ORDER BY evidence_at",
            {"r": selected},
        )
        excluded = await _rows(
            db, "SELECT * FROM v_excluded_intransit WHERE release_id=:r", {"r": selected}
        )
        closed = await _rows(
            db,
            "SELECT * FROM v_true_closed_duration WHERE release_id=:r "
            "ORDER BY true_closed_minutes DESC, order_id",
            {"r": selected},
        )
        compare_a = await _rows(
            db,
            "SELECT * FROM v_key_cases WHERE order_id='WO-20261201-007' "
            "ORDER BY business_cutoff_at, evidence_cutoff_at",
        )
    return {
        "releases": releases,
        "selected": selected,
        "summary": summary,
        "key_board": board,
        "key_segments": segments,
        "late_tickets": late,
        "excluded_intransit": excluded,
        "true_closed": closed,
        "headline_a_versions": compare_a,
    }


def _render_html(payload: dict) -> str:
    releases = payload["releases"]
    selected = payload["selected"]
    summary = payload["summary"] or {}

    tabs = []
    for rel in releases:
        active = " active" if rel["release_id"] == selected else ""
        tabs.append(
            f'<a class="tab{active}" href="/workorder?release={quote(rel["release_id"])}">'
            f'<div class="tab-code">{esc(rel["release_code"])} · {esc(rel["kind"])}</div>'
            f'<div class="tab-label">{esc(rel["label"])}</div>'
            f'<div class="tab-cut">业务截止 {esc(rel["business_cutoff_at"])}<br>'
            f'证据截止 {esc(rel["evidence_cutoff_at"])}</div></a>'
        )
    tabs_html = '<div class="tabs">' + "".join(tabs) + "</div>"

    kpis = [
        ("真正已结耗时", f'{summary.get("true_closed_minutes", 0)} 分钟',
         f'{summary.get("true_closed_order_count", 0)} 单闭环齐备', "#1a7f37"),
        ("待审核证明", f'{summary.get("pending_audit_count", 0)} 单',
         "已办结但缺审核证明", "#9a6700"),
        ("在途办理", f'{summary.get("in_transit_minutes", 0)} 分钟',
         f'{summary.get("in_transit_order_count", 0)} 单开放段', "#0969da"),
        ("被排除在途", f'{summary.get("excluded_segment_minutes", 0)} 分钟',
         "本版证据未覆盖的段", "#cf222e"),
        ("迟签票", f'{summary.get("late_ticket_count", 0)} 张',
         "证据晚于本版截止", "#bc4c00"),
    ]
    kpi_html = '<div class="kpis">' + "".join(
        f'<div class="kpi"><div class="kpi-value" style="color:{color}">{esc(value)}</div>'
        f'<div class="kpi-name">{esc(name)}</div><div class="kpi-sub">{esc(sub)}</div></div>'
        for name, value, sub, color in kpis
    ) + "</div>"

    # 头条 A 的跨版本对照（题面 worked example）
    cmp_rows = []
    for row in payload["headline_a_versions"]:
        highlight = ""
        if row["release_code"] == "R1":
            highlight = ' class="hl-old"'
        elif row["release_code"] == "R2":
            highlight = ' class="hl-new"'
        cmp_rows.append(
            f"<tr{highlight}>"
            f"<td>{esc(row['release_code'])}<br><span class='muted'>{esc(row['release_label'])}</span></td>"
            f"<td>{esc(row['business_cutoff_at'])}<br><span class='muted'>证据 {esc(row['evidence_cutoff_at'])}</span></td>"
            f"<td>{state_badge(row['state_class'], row['state_label'])}</td>"
            f"<td class='num'><b>{row['closed_segment_minutes']}</b></td>"
            f"<td class='num'><b class='blue'>{row['open_segment_minutes']}</b></td>"
            f"<td class='num'>{row['true_closed_minutes']}</td>"
            f"<td>{esc(row['sla_result'])}</td>"
            f"<td>{ticket_list(row['used_ticket_ids'])}</td></tr>"
        )
    compare_table = _table(
        ["版本", "时点", "A 的状态", "已结段(min)", "在途(min)", "真结(min)", "SLA", "采用的真实状态票/凭证"],
        cmp_rows,
    )

    # 选中版本的 A/B 结论
    key_rows = []
    for row in payload["key_board"]:
        key_rows.append(
            f"<tr><td><a href='/{DB_NAME}/work_orders/{quote(row['order_id'])}'>"
            f"{esc(row['order_id'])}</a><br><span class='muted'>{esc(row['department_name'])} · {esc(row['title'])}</span></td>"
            f"<td>{state_badge(row['state_class'], row['state_label'])}</td>"
            f"<td class='num'>{row['closed_segment_minutes']}</td>"
            f"<td class='num'>{row['open_segment_minutes']}</td>"
            f"<td class='num'><b>{row['true_closed_minutes']}</b></td>"
            f"<td class='num'>{esc(row['promise_minutes'])} / {esc(row['sla_result'])}</td>"
            f"<td>{esc(row['missing_closure_evidence'] or '—')}</td>"
            f"<td>{ticket_list(row['used_ticket_ids'])}</td></tr>"
        )
    key_table = _table(
        ["工单", "版本结论", "已结段(min)", "在途(min)", "真正已结(min)", "承诺/SLA", "缺证", "本版采用票"],
        key_rows or ["<tr><td colspan='8' class='muted'>该版本无关键工单快照</td></tr>"],
    )

    seg_rows = []
    for row in payload["key_segments"]:
        seg_rows.append(
            f"<tr><td>{esc(row['segment_id'])}<br><span class='muted'>{esc(row['segment_kind'])}</span></td>"
            f"<td>{esc(row['started_at'])}</td>"
            f"<td>{'已结束' if row['closed'] else '开放'}</td>"
            f"<td class='num'>{row['included_minutes']}</td>"
            f"<td class='num'>{esc(row['promise_minutes'])}</td>"
            f"<td>{esc(row['sla_result'])}</td>"
            f"<td>{ticket_list(row['supporting_ticket_ids'])}</td>"
            f"<td>{esc(row['excluded_reason'] or '—')}</td></tr>"
        )
    seg_table = _table(
        ["办理段", "开始", "端点", "计入时长(min)", "承诺(min)", "SLA", "支持票", "排除原因"],
        seg_rows or ["<tr><td colspan='8' class='muted'>无</td></tr>"],
    )

    late_rows = []
    for row in payload["late_tickets"]:
        late_rows.append(
            f"<tr><td>{ticket_link(row['ticket_id'])}<br><span class='muted'>{esc(row['ticket_kind'])}</span></td>"
            f"<td>{esc(row['order_id'] or '部门级')}</td>"
            f"<td>{esc(row['title'])}</td>"
            f"<td>{esc(row['biz_at'])}</td><td>{esc(row['evidence_at'])}</td>"
            f"<td class='num'><b class='red'>+{row['delay_minutes_vs_signoff']}</b></td>"
            f"<td>{esc(row['same_business_codes_admitting'] or '尚无同业务时点版本收录')}</td></tr>"
        )
    late_table = _table(
        ["迟签票", "工单", "说明", "业务时间", "证据到达", "晚于签发(min)", "后续收录版本"],
        late_rows or ["<tr><td colspan='7' class='muted'>本版本截止后没有迟到票</td></tr>"],
    )

    excl_rows = []
    for row in payload["excluded_intransit"]:
        excl_rows.append(
            f"<tr><td>{esc(row['segment_id'])}<br><span class='muted'>{esc(row['order_id'])} · {esc(row['segment_kind'])}</span></td>"
            f"<td>{esc(row['started_at'])}</td>"
            f"<td class='num'><b class='red'>{row['excluded_in_transit_minutes']}</b></td>"
            f"<td>{esc(row['earliest_evidence_at'])}</td>"
            f"<td>{esc(row['releases_including_segment'])}</td>"
            f"<td>{ticket_list(row['linked_ticket_ids'])}</td></tr>"
        )
    excl_table = _table(
        ["被排除段", "段开始", "被排除在途(min)", "最早证据到达", "首次纳入版本", "关联票"],
        excl_rows or ["<tr><td colspan='6' class='muted'>本版本没有被证据排除的在途段</td></tr>"],
    )

    closed_rows = []
    for row in payload["true_closed"]:
        closed_rows.append(
            f"<tr><td><a href='/{DB_NAME}/work_orders/{quote(row['order_id'])}'>{esc(row['order_id'])}</a> "
            f"<span class='muted'>{esc(row['department_id'])}</span></td>"
            f"<td class='num'><b class='green'>{row['true_closed_minutes']}</b></td>"
            f"<td class='num'>{row['closed_segment_minutes']}</td>"
            f"<td class='num'>{esc(row['promise_minutes'])}</td>"
            f"<td>{esc(row['sla_result'])}</td>"
            f"<td>{ticket_list(row['used_ticket_ids'])}</td></tr>"
        )
    closed_table = _table(
        ["工单", "真正已结耗时(min)", "已结段合计(min)", "承诺(min)", "SLA", "闭环采用票"],
        closed_rows or ["<tr><td colspan='6' class='muted'>本版本无闭环齐备的已结工单</td></tr>"],
    )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>工单时效诊断台 · {esc(summary.get('release_code', '')) if summary else ''}</title>
<style>
:root {{ --border:#d0d7de; --muted:#656d76; --blue:#0969da; --red:#cf222e; --green:#1a7f37; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif; background:#f6f8fa; color:#1f2328; line-height:1.55; }}
header {{ background:#0d2b4e; color:#fff; padding:18px 28px; }}
header h1 {{ margin:0 0 4px; font-size:20px; }}
header p {{ margin:0; color:#c7d6e8; font-size:13px; max-width:1100px; }}
nav {{ padding:8px 28px; background:#fff; border-bottom:1px solid var(--border); font-size:13px; }}
nav a {{ margin-right:14px; color:var(--blue); text-decoration:none; }}
main {{ max-width:1280px; margin:0 auto; padding:20px 28px 60px; }}
.tabs {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(240px,1fr)); gap:10px; margin-bottom:18px; }}
.tab {{ display:block; background:#fff; border:1px solid var(--border); border-radius:8px; padding:10px 14px; text-decoration:none; color:inherit; }}
.tab.active {{ border:2px solid var(--blue); box-shadow:0 0 0 3px #ddf4ff; }}
.tab-code {{ font-weight:700; color:var(--blue); font-size:13px; }}
.tab-label {{ font-weight:600; font-size:14px; margin:2px 0; }}
.tab-cut {{ color:var(--muted); font-size:11.5px; }}
.kpis {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:12px; margin-bottom:22px; }}
.kpi {{ background:#fff; border:1px solid var(--border); border-radius:10px; padding:14px 16px; }}
.kpi-value {{ font-size:24px; font-weight:800; }}
.kpi-name {{ font-weight:600; font-size:13px; }}
.kpi-sub {{ color:var(--muted); font-size:12px; }}
section {{ background:#fff; border:1px solid var(--border); border-radius:10px; padding:16px 18px; margin-bottom:20px; }}
h2 {{ font-size:16px; margin:0 0 4px; }}
.hint {{ color:var(--muted); font-size:12.5px; margin:0 0 12px; }}
.table-wrap {{ overflow-x:auto; }}
table.grid {{ border-collapse:collapse; width:100%; font-size:12.8px; }}
table.grid th, table.grid td {{ border:1px solid var(--border); padding:7px 9px; text-align:left; vertical-align:top; }}
table.grid th {{ background:#f0f3f6; font-weight:700; white-space:nowrap; }}
table.grid td.num {{ text-align:right; white-space:nowrap; }}
table.grid tr.hl-old {{ background:#fff8e1; }}
table.grid tr.hl-new {{ background:#e6f4ea; }}
.muted {{ color:var(--muted); font-size:11.5px; }}
.blue {{ color:var(--blue); }} .red {{ color:var(--red); }} .green {{ color:var(--green); }}
.badge {{ display:inline-block; padding:2px 9px; border-radius:999px; font-size:12px; font-weight:700; white-space:nowrap; }}
.tickets {{ display:flex; flex-wrap:wrap; gap:3px 8px; }}
.tickets a {{ font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:11.5px; }}
a {{ color:var(--blue); }}
footer {{ max-width:1280px; margin:0 auto; padding:0 28px; color:var(--muted); font-size:12px; }}
code {{ background:#eff1f3; padding:1px 5px; border-radius:4px; }}
</style>
</head>
<body>
<header>
  <h1>工单时效诊断台 · 双截止发布版本对照</h1>
  <p>每次发布有<b>业务截止</b>（回答哪个业务时点）与<b>证据截止</b>（哪些票已到达）两个时点；
  各工单以当时有效办理段及其承诺为依据。快照物化并带摘要，局部复查只追加新版本，不改变其它时间段旧版。</p>
</header>
<nav>
  <a href="/">Datasette 首页</a>
  <a href="/{DB_NAME}">诊断库表浏览</a>
  <a href="/{DB_NAME}/key_cases_compare.json">关键对照 JSON</a>
  <a href="/{DB_NAME}/panel_bridge.json">面板症状桥</a>
  <a href="/{DB_NAME}/late_tickets.json">迟签罐头查询</a>
  <a href="/{DB_NAME}/excluded_intransit.json">被排除在途</a>
  <a href="/{DB_NAME}/ticket_provenance.json?order_id=WO-20261201-007">A 票证追溯</a>
  <a href="/workorder/api?release={quote(selected or '')}">本页数据 API</a>
</nav>
<main>
  {tabs_html}
  {kpi_html}
  <section>
    <h2>题面 worked example：工单 WO-20261201-007 的两个版本</h2>
    <p class="hint">周二办理 120 分钟并签发作结；周三 09:00 重开；R1 午间 12:00 发布签发时重开票尚未到达（14:20 才到），
    故 R1 仍见 <b>120 分钟已结</b>；R2 保持同一业务截止 12:00、后移证据截止，应见周三 09:00→12:00 的 <b>180 分钟在途</b>。</p>
    <div class="table-wrap">{compare_table}</div>
  </section>
  <section>
    <h2>所选版本关键工单结论（A 与 B）</h2>
    <p class="hint">B（WO-20261201-014）实际已于周二办结，审核证明 12-03 10:15 才到：R1 只能判“已办结待审核”，R2 才计 220 分钟真正已结。</p>
    <div class="table-wrap">{key_table}</div>
    <h2 style="margin-top:18px">办理段与承诺明细</h2>
    <div class="table-wrap">{seg_table}</div>
  </section>
  <section>
    <h2>① 迟签（证据晚于本版截止/签发）</h2>
    <p class="hint">延迟分钟按票证 evidence_at 与该版 signed_at 的差计算。</p>
    <div class="table-wrap">{late_table}</div>
  </section>
  <section>
    <h2>② 被排除的在途（本版因缺票漏算的开放段）</h2>
    <p class="hint">对照列使用完整票台账按同一业务截止重算；“首次纳入版本”说明补齐发生在哪一版。</p>
    <div class="table-wrap">{excl_table}</div>
  </section>
  <section>
    <h2>③ 真正的已结耗时（闭环所需票齐备才计入）</h2>
    <p class="hint">需审核证明的工单（如 B、N、F、G）在审核票被本版承认后才进入此口径。</p>
    <div class="table-wrap">{closed_table}</div>
  </section>
</main>
<footer>
  数据为 GSB1109-PERSONAL-62964 合成验收场景；重建命令 <code>python workorder_diagnostic/bin/build_diagnostic.py</code>，
  独立探针 <code>python workorder_diagnostic/bin/verify_probe.py</code>。部门分片位于
  <code>workorder_diagnostic/data/shards/dept_d01.db</code> 等，可单独用 Datasette 打开，无需读取无关部门整卷历史。
</footer>
</body>
</html>
"""


async def board_view(request, datasette):
    payload = await _payload(datasette, request.args.get("release"))
    return Response.html(_render_html(payload))


async def api_view(request, datasette):
    payload = await _payload(datasette, request.args.get("release"))
    return Response.json(payload)


@hookimpl
def register_routes():
    return [
        (r"^/workorder$", board_view),
        (r"^/workorder/api$", api_view),
    ]


@hookimpl
def startup(datasette):
    """把 metadata.json 中的罐头查询注册为 stored queries。

    Datasette 1.0a 把罐头查询的配置入口迁到了 config（``-c``），
    旧 metadata 的 ``databases.*.queries`` 不再自动注册；这里让随包插件
    在启动时读取同一份 metadata.json 并注册，保证 ``serve.sh`` 的
    ``--metadata + --plugins-dir`` 组合下罐头查询立即可用。
    """

    async def _register_canned_queries():
        if DB_NAME not in getattr(datasette, "databases", {}):
            return
        try:
            metadata = json.loads(METADATA_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        queries = (
            (metadata.get("databases") or {})
            .get(DB_NAME, {})
            .get("queries")
            or {}
        )
        for name, config in queries.items():
            if isinstance(config, str):
                sql, title = config, None
            else:
                sql, title = config["sql"], config.get("title")
            await datasette.add_query(
                DB_NAME,
                name,
                sql,
                title=title,
                source="plugin",
                is_trusted=True,
            )

    return _register_canned_queries
