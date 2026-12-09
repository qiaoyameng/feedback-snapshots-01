"""Server-rendered HTML for the store-pilot main result page.

Plain HTML + inline CSS only (no JavaScript dialogs, per the repository
AGENTS.md guidance). All dynamic values are HTML-escaped.
"""

from __future__ import annotations

import html
import urllib.parse
from typing import Any


def e(value: Any) -> str:
    if value is None:
        return ""
    return html.escape(str(value), quote=True)


def _query(**params: Any) -> str:
    clean = {key: value for key, value in params.items() if value is not None and value != ""}
    return "/-/store-pilot/?" + urllib.parse.urlencode(clean)


def _pct(value: Any) -> str:
    if value is None:
        return "—"
    return f"{float(value) * 100:.1f}%"


def _num(value: Any, digits: int = 4) -> str:
    if value is None:
        return "—"
    return f"{float(value):.{digits}f}"


def render_overview_html(result: dict, *, db_name: str = "store_pilot") -> str:
    version = result["version"]
    window = result["window"]
    counts = result["counts"]
    original = result["original_analysis"]
    rando = original["randomization"]
    legacy = original["legacy_independent_draw"]
    actual = result["actual_execution"]

    version_links = " ".join(
        f'<a class="chip {"chip-active" if v["version_id"] == version["version_id"] else ""}" '
        f'href="{e(_query(db=db_name, version=v["version_id"], window=window["window_id"]))}">'
        f'{e(v["title"])}</a>'
        for v in result["versions"]
    )
    window_links = " ".join(
        f'<a class="chip {"chip-active" if w["window_id"] == window["window_id"] else ""}" '
        f'href="{e(_query(db=db_name, version=version["version_id"], window=w["window_id"]))}">'
        f'{e(w["label"])}</a>'
        for w in result["windows"]
    )

    cards = f"""
    <section class="cards">
      <div class="card"><div class="card-label">参与对数</div>
        <div class="card-value">{counts['pairs_participating']}<span class="card-sub">/ 共 {counts['pairs_total']} 对</span></div></div>
      <div class="card {'card-warn' if counts['pairs_excluded'] else ''}"><div class="card-label">未齐备对</div>
        <div class="card-value">{counts['pairs_excluded']}<span class="card-sub">对</span></div></div>
      <div class="card"><div class="card-label">实测等权配对差值 T</div>
        <div class="card-value">{_num(original['observed_statistic'])}</div></div>
      <div class="card card-primary"><div class="card-label">抽签票双侧随机化概率</div>
        <div class="card-value">p = {_num(rando['two_sided_p_value'], 4)}</div>
        <div class="card-sub">{rando['extreme_allocation_count']}/{rando['allocation_count']} 个可行分配同样极端</div></div>
      <div class="card"><div class="card-label">独立抽签误报概率（旧算法）</div>
        <div class="card-value card-bad">p = {_num(legacy['two_sided_p_value'], 4)}</div>
        <div class="card-sub">{legacy['allocation_count']} 个独立配对分配 · 已按同票联合换向纠正</div></div>
      <div class="card"><div class="card-label">实际交叉实施均值差</div>
        <div class="card-value">{_num(actual['mean_pair_diff'])}</div>
        <div class="card-sub">{actual['valid_pair_count']} 对可按实际执行比较</div></div>
    </section>
    """

    exclusion_rows = []
    for item in result["excluded_pairs"]:
        exclusion = item["exclusion"] or {}
        exclusion_rows.append(
            f"""<tr class="row-excluded">
              <td>{e(item['pair_id'])}</td><td>{e(item['district_name'])}</td>
              <td><code>{e(item['ticket_id'])}</code></td>
              <td><span class="reason-code">{e(exclusion.get('code'))}</span></td>
              <td class="reason-text">{e(exclusion.get('reason'))}</td>
            </tr>"""
        )
    exclusion_table = (
        '<table class="data"><thead><tr><th>配对</th><th>商圈</th><th>抽签票</th>'
        "<th>原因代码</th><th>为什么被排除（可追溯）</th></tr></thead><tbody>"
        + ("".join(exclusion_rows) or '<tr><td colspan="5" class="empty">本版本/观察窗没有未齐备的对。</td></tr>')
        + "</tbody></table>"
    )

    pair_rows = []
    for pair in result["pairs"]:
        orig = pair.get("original") or {}
        excluded_class = "" if pair["included"] else "row-excluded"
        stores_html = "<br>".join(
            f'<span class="store">{e(s["slot"])}·{e(s["store_id"])} {e(s["name"])}'
            f'｜原组 {e(s["original_arm"] or "—")}｜实际 {e(s["actual_arm"] or "—")}'
            f'｜通过率 {_pct(s["pass_rate"])}（{s["n_passed"]}/{s["n_obs"]}）'
            f'{"｜<b>迟到签署</b>" if (pair.get("exclusion") or {}).get("store_id") == s["store_id"] else ""}'
            "</span>"
            for s in pair["stores"]
        )
        diff = orig.get("pair_diff")
        pair_rows.append(
            f"""<tr class="{excluded_class}">
              <td><strong>{e(pair['pair_id'])}</strong><br><span class="muted">{e(pair.get('label') or '')}</span></td>
              <td>{e(pair['district_name'])}<br><code>{e(pair['ticket_id'])}</code></td>
              <td class="stores-cell">{stores_html}</td>
              <td>{e(orig.get('treatment_store_id') or '—')}<br>{_pct(orig.get('treatment_pass_rate'))}</td>
              <td>{e(orig.get('control_store_id') or '—')}<br>{_pct(orig.get('control_pass_rate'))}</td>
              <td class="num"><strong>{_num(diff)}</strong></td>
              <td>{'✅ 参与' if pair['included'] else '⛔ 排除'}</td>
            </tr>"""
        )
    pair_table = f"""
    <table class="data pair-table">
      <thead><tr><th>配对</th><th>商圈/抽签票</th><th>每对门店有效结果（原分组 / 实际执行 / 通过率）</th>
      <th>原处理店</th><th>原对照店</th><th>配对差值</th><th>状态</th></tr></thead>
      <tbody>{''.join(pair_rows)}</tbody>
    </table>
    """

    ticket_blocks = []
    for ticket in result["ticket_registry"]:
        alloc_rows = []
        for alloc in ticket["allocations"]:
            assignment = "，".join(
                f"{e(pair_id)}→{e(side)}" for pair_id, side in sorted(alloc["assignment"].items())
            )
            alloc_rows.append(
                f"<tr><td><code>{e(alloc['allocation_id'])}</code></td>"
                f"<td>{alloc['alloc_index']}</td>"
                f"<td>{float(alloc['original_chance']):.2f}</td>"
                f"<td>{assignment}</td>"
                f"<td>{'✔ 本次抽签' if alloc['is_observed'] else '可行换向'}</td></tr>"
            )
        ticket_blocks.append(
            f"""<div class="ticket-block">
              <h4><code>{e(ticket['ticket_id'])}</code> · {e(ticket['district_name'])}
                <span class="muted">（{e(ticket.get('drawn_at') or '')}，{e(ticket.get('unit_kind') or '')}）</span></h4>
              <table class="data compact"><thead><tr><th>合法分配</th><th>序号</th><th>原机会</th>
              <th>配对方向（A=侧A门店为处理）</th><th>登记</th></tr></thead>
              <tbody>{''.join(alloc_rows)}</tbody></table>
            </div>"""
        )

    actual_rows_html = []
    for pair in actual["pairs"]:
        block = pair.get("actual")
        if not block:
            continue
        actual_rows_html.append(
            f"<tr><td>{e(pair['pair_id'])}</td><td>{e(pair['district_name'])}</td>"
            f"<td>{e(block['treatment_store_id'])}</td><td>{_pct(block['treatment_pass_rate'])}</td>"
            f"<td>{e(block['control_store_id'])}</td><td>{_pct(block['control_pass_rate'])}</td>"
            f"<td class='num'><strong>{_num(block['pair_diff'])}</strong></td></tr>"
        )
    crossover_html = "".join(
        f"<li><code>{e(c['store_id'])}</code>（{e(c['store_name'])}）："
        f"原分组 {e(c['original_arm'])} → 实际执行 {e(c['actual_arm'])}，"
        f"配对 {e(c['pair_id'])} / {e(c['district_name'])}</li>"
        for c in actual["crossovers"]
    ) or "<li>本窗没有交叉换组门店。</li>"

    notes_html = "".join(f"<li>{e(note)}</li>" for note in result["method_notes"])
    api_links = " ".join(
        f'<a href="{e(_query(db=db_name, version=version["version_id"], window=window["window_id"], format="json"))}">analyze.json</a>'
        f' · <a href="{e("/-/store-pilot/pairs?db=" + urllib.parse.quote(db_name) + "&version=" + urllib.parse.quote(version["version_id"]) + "&window=" + urllib.parse.quote(window["window_id"]))}">pairs.json</a>'
        f' · <a href="{e("/-/store-pilot/tickets?db=" + urllib.parse.quote(db_name))}">tickets.json</a>'
        f' · <a href="{e("/-/store-pilot/versions?db=" + urllib.parse.quote(db_name))}">versions.json</a>'
    )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>门店试点随机化分析 · {e(window['label'])} · {e(version['title'])}</title>
<style>
  :root {{ color-scheme: light; }}
  body {{ font-family: -apple-system, "PingFang SC", "Microsoft YaHei", Segoe UI, sans-serif;
         margin: 0; background: #f5f6f8; color: #1f2933; line-height: 1.55; }}
  header {{ background: #0f3d5c; color: #fff; padding: 20px 28px; }}
  header h1 {{ margin: 0 0 6px; font-size: 22px; }}
  header .meta {{ opacity: .85; font-size: 13px; }}
  main {{ max-width: 1180px; margin: 0 auto; padding: 22px 24px 60px; }}
  .selector {{ background: #fff; border: 1px solid #e2e6ea; border-radius: 10px;
               padding: 12px 16px; margin-bottom: 18px; display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }}
  .selector .group {{ display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }}
  .selector .label {{ font-size: 12px; color: #64707d; margin-right: 4px; }}
  .chip {{ display: inline-block; padding: 4px 12px; border-radius: 999px; font-size: 13px;
           border: 1px solid #c7d0d9; background: #fff; color: #0f3d5c; text-decoration: none; }}
  .chip-active {{ background: #0f3d5c; color: #fff; border-color: #0f3d5c; }}
  section.panel {{ background: #fff; border: 1px solid #e2e6ea; border-radius: 10px;
                   padding: 18px 20px; margin: 18px 0; }}
  h2 {{ font-size: 17px; margin: 0 0 12px; border-left: 4px solid #0f3d5c; padding-left: 10px; }}
  h4 {{ margin: 14px 0 6px; font-size: 14px; }}
  .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; }}
  .card {{ background: #fff; border: 1px solid #e2e6ea; border-radius: 10px; padding: 14px 16px; }}
  .card-primary {{ border-color: #0f3d5c; box-shadow: 0 0 0 1px #0f3d5c inset; }}
  .card-warn {{ border-color: #c0392b; }}
  .card-label {{ font-size: 12px; color: #64707d; }}
  .card-value {{ font-size: 24px; font-weight: 700; margin: 4px 0; }}
  .card-sub {{ font-size: 12px; color: #64707d; }}
  .card-bad {{ color: #b3261e; }}
  table.data {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  table.data th, table.data td {{ border-bottom: 1px solid #eceff3; padding: 8px 10px;
                                  text-align: left; vertical-align: top; }}
  table.data th {{ background: #f0f3f6; font-weight: 600; white-space: nowrap; }}
  table.compact {{ font-size: 12px; }}
  .num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  .row-excluded {{ background: #fdf1f0; }}
  .reason-code {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px;
                 background: #fbe3e0; color: #8a1c12; padding: 2px 6px; border-radius: 4px; }}
  .reason-text {{ color: #7a2018; }}
  .muted {{ color: #64707d; font-size: 12px; }}
  .store {{ display: inline-block; margin: 1px 0; }}
  .ticket-block {{ margin-bottom: 16px; }}
  .note-box {{ background: #eef6fb; border: 1px solid #cfe4f1; border-radius: 8px; padding: 10px 14px; font-size: 13px; }}
  footer {{ max-width: 1180px; margin: 0 auto; padding: 0 24px 40px; font-size: 12px; color: #64707d; }}
  footer a {{ color: #0f3d5c; }}
  ul.notes {{ margin: 6px 0 0; padding-left: 20px; }}
</style>
</head>
<body>
<header>
  <h1>门店试点 · 配对随机化分析主结果</h1>
  <div class="meta">数据库 <code>{e(db_name)}</code> ｜ 版本 {e(version['version_id'])}（{e(version['status'])}，批准截止 {e(version['as_of'])}）
  ｜ 观察窗 {e(window['window_id'])}（{e(window['starts_at'][:10])} ~ {e(window['ends_at'][:10])}）
  ｜ 生成于 {e(result['generated_at'])}</div>
</header>
<main>
  <div class="selector">
    <div class="group"><span class="label">试验版本</span>{version_links}</div>
    <div class="group"><span class="label">观察窗</span>{window_links}</div>
    <div class="group" style="margin-left:auto">{api_links}</div>
  </div>

  {cards}

  <section class="panel">
    <h2>没有齐备的对及排除原因（迟到门店可追溯）</h2>
    {exclusion_table}
  </section>

  <section class="panel">
    <h2>原随机分组 · 每对的有效结果 · 等权配对差值</h2>
    <p class="muted">按原抽签分组（ITT）：每对用两只门店的通过率之差，再对参与配对取等权平均；
    共用同一张抽签票的配对在随机化分配中共同换向。</p>
    {pair_table}
  </section>

  <section class="panel">
    <h2>按该次抽签票核出的双侧随机化概率 · 试验登记（合法分配与原机会）</h2>
    <div class="note-box">
      双侧概率包含所有满足 <code>|T分配| ≥ |T实测|</code> 的可行分配（含与实测同样极端的镜像分配），
      并按登记的原机会加权；本次实测对应分配为
      <code>{e(', '.join(rando['observed_allocation_ids']))}</code>。
    </div>
    {''.join(ticket_blocks)}
  </section>

  <section class="panel">
    <h2>实际交叉实施（另列）</h2>
    <p class="muted">按门店真实执行的组别计算，仅作实施效果描述；不使用原抽签票的随机化概率。</p>
    <table class="data"><thead><tr><th>配对</th><th>商圈</th><th>实际处理店</th><th>通过率</th>
      <th>实际对照店</th><th>通过率</th><th>实际配对差值</th></tr></thead>
      <tbody>{''.join(actual_rows_html) or '<tr><td colspan="7" class="empty">无可用实际执行比较。</td></tr>'}</tbody></table>
    <h4>交叉换组门店</h4>
    <ul>{crossover_html}</ul>
  </section>

  <section class="panel">
    <h2>方法与口径</h2>
    <ul class="notes">{notes_html}</ul>
  </section>
</main>
<footer>
  本页由 Datasette 门店试点分析插件 <code>datasette.store_pilot_plugin</code> 生成；
  底层表 <code>pilot_*</code> 与视图 <code>v_pilot_main_summary</code>、<code>v_pilot_incomplete_pairs</code>、
  <code>v_pilot_pair_effective_results</code> 可直接在 Datasette 中查询。
</footer>
</body>
</html>
"""
