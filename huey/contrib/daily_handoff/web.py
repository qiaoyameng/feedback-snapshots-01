"""交接入口的网页与只读 JSON API（仅用标准库）。

页面把三类可核对信息放在一起：

1. 真实任务动作（Huey 信号 + 流水线阶段）；
2. 可读日报成品（可直接打开 Markdown 原文）；
3. 来源回执与严格口径的成品来源清单。

旧网页「只要任务带批名跑过就列为成品来源」的错误口径在页面上作为
对照区保留，并明确标注被严格来源清单排除的运行及其停止位置。
每次请求都从 ``events.jsonl`` 重新重放，因此重开页面/换查询顺序
看到的区别与磁盘记录一致。
"""

from __future__ import annotations

import dataclasses
import html
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .constants import EVENT_LABELS
from .ledger import HandoffStore


def _e(value) -> str:
    if value is None:
        return ''
    return html.escape(str(value))


def _table(headers: list[str], rows: list[list[str]]) -> str:
    head = ''.join('<th>%s</th>' % _e(h) for h in headers)
    body_rows = []
    for row in rows:
        cells = ''.join('<td>%s</td>' % cell for cell in row)
        body_rows.append('<tr>%s</tr>' % cells)
    return ('<table><thead><tr>%s</tr></thead><tbody>%s</tbody></table>'
            % (head, ''.join(body_rows) or
               '<tr><td colspan="%d" class="empty">（无记录）</td></tr>'
               % len(headers)))


def _params_json(value) -> str:
    return '<details><summary>原参数</summary><pre>%s</pre></details>' % _e(
        json.dumps(value or {}, ensure_ascii=False, indent=2, default=str))


def render_html(state_dir: str | Path, store: HandoffStore | None = None) -> str:
    store = store or HandoffStore.open(state_dir)
    ctx = store.handoff_context()
    audit = store.source_audit()

    source_rows = []
    for item in audit['sources']:
        artifact = item['artifact']
        report_link = ('<a href="/report?run_id=%s">读取日报</a>'
                       % _e(item['run_id']))
        receipt_link = ('<a href="/receipt?receipt_id=%s">回执文件</a>'
                        % _e(item['receipt_id']))
        checksum = ('<span class="ok">校验一致</span>'
                    if item['artifact_checksum_ok']
                    else '<span class="bad">校验不符</span>')
        source_rows.append([
            _e(item['issue_no']),
            _e(item['logical_date']),
            '%s<br><span class="muted">%s · %s</span>' % (
                _e(item['batch_name']), _e(item['batch_source_label']),
                _e(item['trigger_label'])),
            '#%s' % _e(item['attempt_no']),
            '<code>%s</code>' % _e(item['run_id']),
            _e(item['publication_id']),
            _e(item['receipt_id']),
            '<code>%s</code><br>%s' % (_e(artifact['relpath']), checksum),
            '%s %s' % (report_link, receipt_link),
            _params_json(item['original_params']),
        ])

    excluded_rows = []
    for item in audit['excluded_runs']:
        excluded_rows.append([
            '<code>%s</code>' % _e(item['run_id']),
            _e(item['trigger']),
            _e(item['batch_name']),
            _e(item['logical_date']),
            '#%s' % _e(item['attempt_no']),
            '<span class="badge status-%s">%s</span>' % (
                _e(item['status']), _e(item['status'])),
            _e(item['stop_point_label']),
            _e(item['reason']),
            '有' if item['has_artifact'] else '无',
            '有' if item['has_publish_relation'] else '无',
        ])

    run_rows = []
    for run in ctx['runs']:
        rel = ''
        if run['artifact']:
            rel = '<a href="/report?run_id=%s">%s</a>' % (
                _e(run['run_id']), _e(run['artifact']['filename']))
        pub = ('<code>%s</code>' % _e(run['publication']['publication_id'])) \
            if run['publication'] else '<span class="bad">无发布关系</span>'
        run_rows.append([
            '<code>%s</code>' % _e(run['run_id']),
            _e(run['task_name']),
            _e(run['trigger']),
            _e(run['batch_name']),
            _e(run['batch_source']),
            _e(run['logical_date']),
            '#%s' % _e(run['attempt_no']),
            '<span class="badge status-%s">%s</span>' % (
                _e(run['status']), _e(run['status'])),
            _e(_stop_label(run['stop_point'])),
            rel or '—',
            pub,
            str(run['duplicate_delivery_count']),
        ])

    action_rows = []
    for row in ctx['actions']:
        label = EVENT_LABELS.get(row.get('event', ''), row.get('event', ''))
        detail = row.get('detail') or {}
        detail_text = ''
        if detail:
            detail_text = _e(json.dumps(detail, ensure_ascii=False,
                                         default=str))
        action_rows.append([
            str(row.get('seq')),
            _e(row.get('ts')),
            _e(row.get('kind')),
            '%s<br><span class="muted">%s</span>' % (
                _e(row.get('event')), _e(label)),
            '<code>%s</code>' % _e(row.get('run_id') or ''),
            _e(row.get('task_name') or row.get('task_id') or ''),
            '<pre class="detail">%s</pre>' % detail_text,
        ])

    report_rows = []
    for artifact in ctx['artifacts']:
        report_rows.append([
            _e(artifact['title']),
            _e(artifact['issue_no']),
            _e(artifact['logical_date']),
            _e(artifact['batch_name']),
            '#%s' % _e(artifact['attempt_no']),
            '<code>%s</code>' % _e(artifact['run_id']),
            '<a href="/report?run_id=%s">打开可读日报</a>' % _e(
                artifact['run_id']),
            _e(artifact['sha256'][:12]),
        ])

    receipt_rows = []
    for receipt in ctx['receipts']:
        kind = '来源回执' if receipt['receipt_type'] == 'source' else '失败回执'
        receipt_rows.append([
            _e(receipt['receipt_id']),
            kind,
            '<code>%s</code>' % _e(receipt['run_id'] or ''),
            _e(receipt['issue_no']),
            _e(receipt['batch_name']),
            _e(receipt['stop_point'] or '—'),
            _e(receipt['reason'] or '—'),
            '<a href="/receipt?receipt_id=%s">查看回执</a>' % _e(
                receipt['receipt_id']),
        ])

    rejection_rows = []
    for rejection in ctx['rejections']:
        rejection_rows.append([
            _e(rejection['rejection_id']),
            _e(rejection['ts']),
            '<code>%s</code>' % _e(rejection['raw_batch_name']),
            _e(rejection['reason']),
            _params_json(rejection['params']),
        ])

    legacy_rows = []
    for item in ctx['legacy_name_based_listing']:
        legacy_rows.append([
            '<code>%s</code>' % _e(item['run_id']),
            _e(item['batch_name']),
            _e(item['trigger']),
            _e(item['logical_date']),
            '#%s' % _e(item['attempt_no']),
            _e(item['status']),
        ])

    return PAGE_TEMPLATE.format(
        state_dir=_e(str(state_dir)),
        source_count=len(audit['sources']),
        excluded_count=len(audit['excluded_runs']),
        run_count=len(ctx['runs']),
        action_count=len(ctx['actions']),
        report_count=len(ctx['artifacts']),
        receipt_count=len(ctx['receipts']),
        rejection_count=len(ctx['rejections']),
        sources_table=_table(
            ['出件号', '逻辑日期', '批名/来源/触发', '尝试', '运行ID',
             '发布记录', '来源回执', '真实成品/校验', '交接', '操作员原参数'],
            source_rows),
        excluded_table=_table(
            ['运行ID', '触发', '批名（显示）', '逻辑日期', '尝试', '状态',
             '停止位置', '排除原因', '成品', '发布关系'],
            excluded_rows),
        runs_table=_table(
            ['运行ID', 'Huey 任务', '触发', '批名', '批名来源',
             '逻辑日期', '尝试', '状态', '停止位置', '成品', '发布关系',
             '重复投递'],
            run_rows),
        actions_table=_table(
            ['序号', '时间', '类别', '动作', '运行ID', '任务', '详情'],
            action_rows),
        reports_table=_table(
            ['日报标题', '出件号', '逻辑日期', '批名', '尝试', '运行ID',
             '阅读', 'SHA-256 前缀'],
            report_rows),
        receipts_table=_table(
            ['回执ID', '类型', '运行ID', '出件号', '批名', '停止位置',
             '原因', '查看'],
            receipt_rows),
        rejection_table=_table(
            ['拒收ID', '时间', '原始批名', '规则', '提交参数'],
            rejection_rows),
        legacy_table=_table(
            ['运行ID', '批名', '触发', '逻辑日期', '尝试', '业务状态'],
            legacy_rows),
    )


def _stop_label(point: str | None) -> str:
    from .constants import STOP_POINT_LABELS
    return STOP_POINT_LABELS.get(point or '', point or '—')


PAGE_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Huey 日报交接入口</title>
<style>
:root {{ color-scheme: light dark; }}
body {{ font-family: -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif;
       margin: 0; background: #f5f6f8; color: #1f2329; }}
header {{ background: #1f3a5f; color: #fff; padding: 20px 28px; }}
header h1 {{ margin: 0 0 6px; font-size: 22px; }}
header .meta {{ opacity: .85; font-size: 13px; }}
main {{ padding: 20px 28px 60px; max-width: 1500px; margin: 0 auto; }}
section {{ background: #fff; border: 1px solid #e3e6eb; border-radius: 10px;
          padding: 16px 20px; margin: 18px 0; box-shadow: 0 1px 2px rgba(0,0,0,.04); }}
h2 {{ font-size: 17px; margin: 0 0 12px; border-left: 4px solid #2f6fed;
     padding-left: 10px; }}
h2 .count {{ font-size: 12px; background: #eef3ff; color: #2f6fed;
            border-radius: 10px; padding: 2px 9px; margin-left: 8px; }}
table {{ border-collapse: collapse; width: 100%; font-size: 12.5px; }}
th, td {{ border: 1px solid #e6e8ee; padding: 7px 9px; text-align: left;
         vertical-align: top; }}
th {{ background: #f0f2f7; font-weight: 600; white-space: nowrap; }}
tr:nth-child(even) td {{ background: #fafbfd; }}
code, pre {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
            font-size: 11.5px; }}
pre {{ white-space: pre-wrap; word-break: break-all; margin: 6px 0 0;
      max-width: 420px; }}
details summary {{ cursor: pointer; color: #2f6fed; }}
.muted {{ color: #7a8290; font-size: 11.5px; }}
.badge {{ display: inline-block; padding: 1px 8px; border-radius: 10px;
         font-size: 11.5px; white-space: nowrap; }}
.status-published {{ background: #e6f7ec; color: #137a3d; }}
.status-stopped {{ background: #fff1e6; color: #b3541e; }}
.status-unacknowledged {{ background: #fff8d6; color: #8a6d00; }}
.status-rejected {{ background: #fdeaea; color: #b42318; }}
.status-duplicate {{ background: #eef0f3; color: #475467; }}
.ok {{ color: #137a3d; }} .bad {{ color: #b42318; font-weight: 600; }}
.empty {{ text-align: center; color: #98a2b3; }}
.api a {{ display: inline-block; margin-right: 12px; color: #2f6fed;
         text-decoration: none; font-size: 13px; }}
.note {{ background: #f0f6ff; border-left: 4px solid #2f6fed; padding: 10px 14px;
        border-radius: 6px; font-size: 13px; margin-bottom: 12px; }}
.warn {{ background: #fff6ed; border-left-color: #e08a3c; }}
</style>
</head>
<body>
<header>
  <h1>Huey 日报 · 交接入口</h1>
  <div class="meta">状态目录：<code>{state_dir}</code>　|　严格成品来源 {source_count} 条 ·
    排除运行 {excluded_count} 个 · 运行 {run_count} 次 · 任务动作 {action_count} 条 ·
    可读日报 {report_count} 份 · 回执 {receipt_count} 份 · 拒收 {rejection_count} 条</div>
</header>
<main>
  <section class="api">
    <h2>机器可读交接 API</h2>
    <a href="/api/state">/api/state（全量）</a>
    <a href="/api/sources">/api/sources</a>
    <a href="/api/runs">/api/runs</a>
    <a href="/api/actions">/api/actions</a>
    <a href="/api/reports">/api/reports</a>
    <a href="/api/receipts">/api/receipts</a>
    <a href="/api/publications">/api/publications</a>
    <a href="/api/rejections">/api/rejections</a>
  </section>

  <section>
    <h2>成品来源（严格口径：真实成品 + 来源回执 + 发布记录）<span class="count">{source_count}</span></h2>
    <div class="note">已发日报在此追到操作员/触发的<b>原参数</b>与它<b>真正的成品</b>；
      同一逻辑出件号被不同运行重新领取并发布时，各自拥有独立来源。</div>
    {sources_table}
  </section>

  <section>
    <h2>未列为来源的运行与停止位置（纠正旧网页误列）<span class="count">{excluded_count}</span></h2>
    <div class="note warn">周期任务即使显示默认批名「晨班」，只要在写盘前停止或签收未达，
      就<b>没有发布关系</b>，不得出现在成品来源中。</div>
    {excluded_table}
  </section>

  <section>
    <h2>全部任务运行（两种触发 · 逻辑日期 · 尝试编号）<span class="count">{run_count}</span></h2>
    {runs_table}
  </section>

  <section>
    <h2>可读日报成品<span class="count">{report_count}</span></h2>
    {reports_table}
  </section>

  <section>
    <h2>来源回执与失败回执<span class="count">{receipt_count}</span></h2>
    {receipts_table}
  </section>

  <section>
    <h2>真实任务动作（Huey 信号 + 流水线阶段）<span class="count">{action_count}</span></h2>
    {actions_table}
  </section>

  <section>
    <h2>空白批名拒收记录<span class="count">{rejection_count}</span></h2>
    {rejection_table}
  </section>

  <section>
    <h2>对照：旧网页按批名的误列口径（不作为来源）</h2>
    <div class="note warn">旧页面把所有带「晨班」批名跑过的任务都列成成品来源，
      包括写盘前停止的周期任务；交接入口以严格来源清单为准。</div>
    {legacy_table}
  </section>
</main>
</body>
</html>
"""


@dataclasses.dataclass(frozen=True)
class HttpResponse:
    status: int
    content_type: str
    body: bytes


def _http_json(payload, status: int = 200) -> HttpResponse:
    return HttpResponse(
        status=status,
        content_type='application/json; charset=utf-8',
        body=json.dumps(payload, ensure_ascii=False, indent=2,
                        default=str).encode('utf-8'))


def _http_text(text: str,
               content_type: str = 'text/plain; charset=utf-8',
               status: int = 200) -> HttpResponse:
    return HttpResponse(status=status, content_type=content_type,
                        body=text.encode('utf-8'))


def _query_first(query: dict, key: str) -> str | None:
    values = query.get(key)
    return values[0] if values else None


def dispatch(state_dir: str | Path, path: str,
             query: dict | None = None) -> HttpResponse:
    """纯路由：给定状态目录、路径与查询参数，返回 HTTP 响应。

    不依赖 socket，因此回归测试可以直接核对每个交接入口的输出；
    :func:`build_handler` 只是把 :class:`BaseHTTPRequestHandler` 适配到它。
    """
    state_path = Path(state_dir)
    query = query or {}
    store = HandoffStore.open(state_path)
    try:
        if path == '/':
            return _http_text(render_html(state_path, store),
                              'text/html; charset=utf-8')
        if path == '/api/state':
            return _http_json(store.handoff_context())
        if path == '/api/sources':
            return _http_json(store.source_entries())
        if path == '/api/audit':
            return _http_json(store.source_audit())
        if path == '/api/runs':
            return _http_json([run.to_dict() for run in store.runs()])
        if path == '/api/actions':
            return _http_json(store.actions())
        if path == '/api/real-actions':
            return _http_json(store.real_task_actions())
        if path == '/api/reports':
            return _http_json([a.to_dict() for a in store.artifacts()])
        if path == '/api/receipts':
            return _http_json([r.to_dict() for r in store.receipts()])
        if path == '/api/publications':
            return _http_json([p.to_dict() for p in store.publications()])
        if path == '/api/rejections':
            return _http_json([r.to_dict() for r in store.rejections()])
        if path == '/report':
            return _dispatch_report(state_path, store, query)
        if path == '/receipt':
            return _dispatch_receipt(state_path, store, query)
        return _http_json({'error': 'not found', 'path': path}, status=404)
    except Exception as exc:  # 入口自身的错误也要可核对
        return _http_json({'error': '%s: %s' % (type(exc).__name__, exc)},
                          status=500)


def _dispatch_report(state_path: Path, store: HandoffStore,
                      query: dict) -> HttpResponse:
    run_id = _query_first(query, 'run_id')
    issue_no = _query_first(query, 'issue_no')
    logical_date = _query_first(query, 'logical_date')
    attempt_raw = _query_first(query, 'attempt_no')
    attempt_no = int(attempt_raw) if attempt_raw else None
    documents = store.report_documents(
        issue_no=issue_no, run_id=run_id,
        logical_date=logical_date, attempt_no=attempt_no)
    if len(documents) == 1:
        return _http_text(render_report_page(documents[0]),
                           'text/html; charset=utf-8')
    if not documents:
        return _http_text('<h1>日报不存在</h1>',
                          'text/html; charset=utf-8', status=404)
    links = ''.join(
        '<li><a href="/report?run_id=%s">%s · %s · 尝试%s · %s</a></li>'
        % (_e(d.artifact.run_id), _e(d.artifact.issue_no),
           _e(d.artifact.logical_date), _e(d.artifact.attempt_no),
           _e(d.artifact.filename))
        for d in documents)
    return _http_text(
        '<html><body><h1>同号多份日报，请选择运行</h1><ul>%s</ul></body></html>'
        % links, 'text/html; charset=utf-8')


def _dispatch_receipt(state_path: Path, store: HandoffStore,
                      query: dict) -> HttpResponse:
    receipt_id = _query_first(query, 'receipt_id')
    if not receipt_id:
        return _http_text('<h1>缺少 receipt_id</h1>',
                          'text/html; charset=utf-8', status=400)
    matches = [r for r in store.receipts() if r.receipt_id == receipt_id]
    if not matches:
        return _http_text('<h1>回执不存在：%s</h1>' % _e(receipt_id),
                          'text/html; charset=utf-8', status=404)
    receipt = matches[0].to_dict()
    file_path = state_path / 'receipts' / ('%s.json' % receipt_id)
    raw = (file_path.read_text(encoding='utf-8') if file_path.exists()
           else json.dumps(receipt, ensure_ascii=False, indent=2))
    return _http_text('<html><body><pre>%s</pre></body></html>' % _e(raw),
                      'text/html; charset=utf-8')


def build_handler(state_dir: str | Path):
    state_path = Path(state_dir)

    class HandoffHandler(BaseHTTPRequestHandler):
        server_version = 'DailyHandoff/1.0'

        def log_message(self, fmt, *args):  # 安静一些
            return

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            response = dispatch(state_path, parsed.path,
                                parse_qs(parsed.query))
            self.send_response(response.status)
            self.send_header('Content-Type', response.content_type)
            self.send_header('Content-Length', str(len(response.body)))
            self.end_headers()
            self.wfile.write(response.body)

    return HandoffHandler


def render_report_page(doc) -> str:
    return """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>日报 {issue}</title>
<style>body{{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
max-width:900px;margin:30px auto;padding:0 20px;line-height:1.7}}
pre{{white-space:pre-wrap;font-family:inherit;background:#f7f8fa;padding:18px;
border-radius:8px;border:1px solid #e3e6eb}}</style></head>
<body><pre>{text}</pre></body></html>""".format(
        issue=_e(doc.artifact.issue_no), text=_e(doc.text))


def serve(state_dir: str | Path, host: str = '127.0.0.1',
          port: int = 8765) -> ThreadingHTTPServer:
    handler = build_handler(state_dir)
    httpd = ThreadingHTTPServer((host, port), handler)
    actual_port = httpd.server_address[1]
    print('Huey 日报交接入口已启动：http://%s:%d/ （状态目录 %s）'
          % (host, actual_port, Path(state_dir).resolve()))
    print('按 Ctrl+C 停止。')
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return httpd


class ServerThread:
    """测试用上下文：在后台线程启动网页入口。"""

    def __init__(self, state_dir: str | Path, host: str = '127.0.0.1',
                 port: int = 0):
        self.httpd = ThreadingHTTPServer((host, port), build_handler(state_dir))
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return self.httpd.server_address[1]

    def __enter__(self) -> 'ServerThread':
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
