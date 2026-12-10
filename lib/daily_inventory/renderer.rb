# frozen_string_literal: true

module DailyInventory
  # Renders the per-window and overview HTML deliverables. Pages are fully
  # self-contained (inline CSS, no external requests) so each window history
  # can be opened independently via file://.
  module HtmlRenderer
    module_function

    def escape_html(value)
      value.to_s
          .gsub('&', '&amp;').gsub('<', '&lt;').gsub('>', '&gt;')
          .gsub('"', '&quot;').gsub("'", '&#39;')
    end

    def badge_class(status)
      case status
      when 'conflict' then 'badge-conflict'
      when 'settled' then 'badge-ok'
      when 'deduplicated' then 'badge-ok'
      when 'predelivered' then 'badge-prior'
      else 'badge-warn'
      end
    end

    def render_window(result, generated_at:, bodies: {})
      entry = result.ledger_entry
      title = "#{result.label} · 日报库存交付窗口"
      result.instance_variable_set(:@bodies, bodies)
      [
        '<!DOCTYPE html>',
        '<html lang="zh-CN">',
        '<head>',
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<title>#{escape_html(title)}</title>",
        "<style>\n#{STYLES}\n</style>",
        '</head>',
        '<body>',
        '<main class="page">',
        "<header class=\"page-header\">",
        '<div class="crumbs"><a href="../index.html">三窗总览</a> / 窗口交付结果</div>',
        "<h1>#{escape_html(result.label)}",
        "<span class=\"badge #{badge_class(result.status)}\">#{escape_html(result.status_label)}</span></h1>",
        "<p class=\"meta\">窗口键 <code>#{escape_html(result.key)}</code> · 生成于 #{escape_html(generated_at)} · 实际发起请求 #{result.request_count} 次</p>",
        '</header>',
        conclusion_banner(result),
        conflict_comparison(result),
        evidence_section(result),
        content_groups_section(entry),
        timeline_section(result),
        '<footer class="page-footer">本页面为自包含交付结果，可独立打开；机器可读结果见同目录 <code>' +
        "#{escape_html(Codes.slug(result.key))}.json</code>，逐窗历史见 <code>../history/#{escape_html(Codes.slug(result.key))}.jsonl</code>。</footer>",
        '</main>',
        '</body>',
        '</html>'
      ].join("\n")
    end

    def render_index(window_results, summary:, generated_at:)
      cards = window_results.map do |result|
        entry = result.ledger_entry
        detail =
          if result.status == 'conflict'
            "两个来源正式内容不一致（#{entry.content_groups.size} 种内容），已并列保留冲突"
          elsif result.status == 'predelivered'
            '旧站此前已交付，本次运行无额外请求，证据保留'
          elsif result.status == 'deduplicated'
            "#{entry.arrival_count} 份一致到达，去重后入账 1 条"
          elsif result.status == 'settled'
            '旧站正常取数并结清'
          else
            result.status_label
          end
        <<~CARD
          <a class="card #{badge_class(result.status)}" href="windows/#{Codes.slug(result.key)}.html">
            <div class="card-head">
              <span class="card-title">#{escape_html(result.label)}</span>
              <span class="badge #{badge_class(result.status)}">#{escape_html(result.status_label)}</span>
            </div>
            <p class="card-key"><code>#{escape_html(result.key)}</code></p>
            <p class="card-detail">#{escape_html(detail)}</p>
            <p class="card-link">打开该窗口的可查看交付结果 →</p>
          </a>
        CARD
      end.join("\n")

      <<~HTML
        <!DOCTYPE html>
        <html lang="zh-CN">
        <head>
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>日报按地区和日期追库存 · 三窗交付总览</title>
        <style>
        #{STYLES}
        </style>
        </head>
        <body>
        <main class="page">
        <header class="page-header">
          <h1>日报库存追更 · 三窗交付总览</h1>
          <p class="meta">题面 GSB1109-PERSONAL-63050 · 生成于 #{escape_html(generated_at)} · 共 #{summary['window_count']} 个窗口 · 账本 #{summary['ledger_entry_count']} 条（每窗一条） · 实际 HTTP 请求 #{summary['request_count']} 次</p>
        </header>
        <section class="cards">
        #{cards}
        </section>
        <section class="panel">
          <h2>对账 invariants</h2>
          <ul class="checklist">
            #{summary['invariants'].map { |name, ok| "<li class=\"#{ok ? 'ok' : 'bad'}\"><span class=\"mark\">#{ok ? '✓' : '✗'}</span> #{escape_html(invariant_label(name))}</li>" }.join("\n")}
          </ul>
          <p class="meta">完整证据索引：<code>run-evidence.json</code> · 账本：<code>ledger.json</code> / <code>ledger.csv</code> · 逐窗历史：<code>history/&lt;window&gt;.jsonl</code></p>
        </section>
        <footer class="page-footer">三个窗口的 HTML 与 JSONL 历史彼此独立，可分别打开。</footer>
        </main>
        </body>
        </html>
      HTML
    end

    def invariant_label(name)
      {
        'jia_monday_no_extra_request' => '甲周一：无额外请求，沿用旧站已交付结果',
        'jia_tuesday_booked_once' => '甲周二：两份到达只入账一次',
        'jia_tuesday_conflict_visible' => '甲周二：不同正式内容的冲突被显式呈现',
        'conflict_not_masked_by_order' => '冲突不依赖响应先后，顺序无关',
        'yi_tuesday_settled' => '乙周二：仍从旧站正常结清',
        'evidence_url_and_body_date_kept' => '保留实际请求地址与正文声明日期证据',
        'histories_independently_openable' => '三窗历史可独立打开'
      }.fetch(name, name)
    end

    def conclusion_banner(result)
      entry = result.ledger_entry
      case result.status
      when 'conflict'
        diffs = conflict_diffs(result)
        diff_text = diffs.empty? ? '' : " 差异行：#{diffs.map { |d| "#{escape_html(d[:label])}（#{d[:values].join(' vs ')}）" }.join('；')}。"
        <<~HTML
          <section class="banner banner-conflict">
            <h2>冲突未按响应先后掩盖</h2>
            <p>甲周二的两个来源都报告了正文自标「周二」的正式内容，但内容指纹不同。系统保留全部候选与证据，账本只登记 <strong>1 条冲突记录</strong>，不自动选择先到或后到的一方。#{diff_text}</p>
          </section>
        HTML
      when 'deduplicated'
        <<~HTML
          <section class="banner banner-ok">
            <h2>重复到达已去重</h2>
            <p>该窗口有 #{entry.arrival_count} 份到达，正文声明一致且正式内容指纹相同，因此只入账一次；两份来源地址均保留在证据中。</p>
          </section>
        HTML
      when 'predelivered'
        mismatch = result.misdeclared.size
        extra = result.cross_arrivals.size
        note = +''
        note << "本次运行没有为该窗口发起任何额外 HTTP 请求，直接呈现旧站已交的交付结果及其原始请求地址与正文声明。"
        note << " 迁移期间另有 #{extra} 次面向其他窗口的请求，其正文自标为本窗口（见下方跨窗到达），仅作佐证，不产生第二次入账。" if extra.positive?
        note << " 另有 #{mismatch} 次请求的正文声明与所请求窗口不符，已在对应窗口留证。" if mismatch.positive?
        <<~HTML
          <section class="banner banner-prior">
            <h2>旧站已交付 · 无额外请求</h2>
            <p>#{note}</p>
          </section>
        HTML
      when 'settled'
        <<~HTML
          <section class="banner banner-ok">
            <h2>正常结清</h2>
            <p>从旧站取得正文自标「#{escape_html(result.ledger_entry&.date_label)}」的正式日报，单一来源，账本登记一条已结清记录。</p>
          </section>
        HTML
      else
        <<~HTML
          <section class="banner banner-warn">
            <h2>未结清</h2>
            <p>该窗口状态为 #{escape_html(result.status)}，请检查证据表中的传输错误。</p>
          </section>
        HTML
      end
    end

    def conflict_comparison(result)
      return '' unless result.conflict
      groups = result.conflict['groups'] || []
      rows = union_rows(groups)
      return '' if rows.empty?

      head = groups.each_with_index.map do |group, index|
        sources = group['sources'] || []
        src = sources.first
        label = "来源 #{index + 1}：#{escape_html(src&.dig('station'))}（#{escape_html(src&.dig('role'))}）"
        "<th>#{label}<br><code class=\"url-cell\">#{escape_html(src&.dig('requested_url'))}</code></th>"
      end.join
      body_rows = rows.map do |row|
        cells = groups.map do |group|
          value = row[:values_by_group][group['fingerprint']]
          unit = row[:unit_by_group][group['fingerprint']]
          "<td class=\"num\">#{escape_html(format_quantity(value))}#{unit ? " #{escape_html(unit)}" : ''}</td>"
        end.join
        diff = row[:distinct].size > 1
        "<tr class=\"#{diff ? 'diff-row' : ''}\"><th class=\"row-label\">#{escape_html(row[:label])}</th>#{cells}<td class=\"diff-mark\">#{diff ? '冲突' : '一致'}</td></tr>"
      end.join("\n")

      <<~HTML
        <section class="panel">
          <h2>正式内容并列对比</h2>
          <table class="compare">
            <thead><tr><th>库存项</th>#{head}<th>判定</th></tr></thead>
            <tbody>#{body_rows}</tbody>
          </table>
          <p class="hint">红色行为两个来源报告不同的正式内容；系统不依据响应先后选择其中任一版本。</p>
        </section>
      HTML
    end

    def evidence_section(result)
      records = result.attempts || []
      cross = result.cross_arrivals || []
      mis = result.misdeclared || []
      bodies = result.instance_variable_get(:@bodies) || {}

      rows = records.map { |record| evidence_row(record, context: :attempt, bodies: bodies) }.join("\n")
      cross_rows = cross.map { |record| evidence_row(record, context: :cross, bodies: bodies) }.join("\n")
      mis_rows = mis.map do |item|
        <<~ROW
          <tr class="mismatch-row">
            <td>#{item['seq']}</td>
            <td>#{escape_html(item['station'])}<br><span class="role">#{escape_html(item['role'])}</span></td>
            <td class="url"><code>#{escape_html(item['requested_url'])}</code></td>
            <td>—</td>
            <td><span class="badge badge-warn">请求 #{escape_html(item['requested_window'])} / 正文标 #{escape_html(item['declared_window'])}</span><br><span class="role">#{escape_html(item['date_label'])} · #{escape_html(item['note'])}</span></td>
            <td><a href="#{body_link(item['body_file'], result.key)}">原始正文</a></td>
          </tr>
        ROW
      end.join("\n")

      sections = +''
      unless rows.empty?
        sections << <<~HTML
          <section class="panel">
            <h2>请求与正文声明证据（本窗发起的请求）</h2>
            <table class="evidence">
              <thead><tr><th>#</th><th>来源/角色</th><th>实际请求地址</th><th>状态</th><th>正文声明</th><th>原始证据</th></tr></thead>
              <tbody>#{rows}</tbody>
            </table>
          </section>
        HTML
      end
      unless mis_rows.empty?
        sections << <<~HTML
          <section class="panel">
            <h2>日期/地区声明不符的到达</h2>
            <table class="evidence">
              <thead><tr><th>#</th><th>来源/角色</th><th>请求地址</th><th>状态</th><th>声明对比</th><th>正文</th></tr></thead>
              <tbody>#{mis_rows}</tbody>
            </table>
          </section>
        HTML
      end
      unless cross_rows.empty?
        sections << <<~HTML
          <section class="panel">
            <h2>跨窗到达（其他窗口的请求，正文声明为本窗）</h2>
            <table class="evidence">
              <thead><tr><th>#</th><th>来源/角色</th><th>实际请求地址</th><th>状态</th><th>正文声明</th><th>原始证据</th></tr></thead>
              <tbody>#{cross_rows}</tbody>
            </table>
          </section>
        HTML
      end
      sections
    end

    def evidence_row(record, context:, bodies: {})
      declared = record['declared'] || {}
      declared_text =
        if declared.empty?
          '<span class="role">无可解析声明</span>'
        else
          "#{escape_html(declared['region_label'] || declared['region'])} · #{escape_html(declared['date_label'] || declared['date'])}" \
          "<br><code class=\"fp\">#{escape_html((declared['fingerprint'] || '')[0, 22])}…</code>"
        end
      status = record['status'] || (record['ok'] ? 'ok' : 'error')
      body_link_html =
        if record['body_file']
          "<a href=\"#{body_link(record['body_file'], nil)}\">原始正文文件</a>"
        else
          '—'
        end
      raw_body = bodies[record['seq']]
      raw_details =
        if raw_body && !raw_body.to_s.empty?
          "<details class=\"raw-body\"><summary>正文原文（sha256 #{escape_html((record['body_sha256'] || '')[0, 12])}）</summary><pre>#{escape_html(raw_body)}</pre></details>"
        else
          ''
        end
      <<~ROW
        <tr>
          <td>#{record['seq']}</td>
          <td>#{escape_html(record['station'])}<br><span class="role">#{escape_html(record['role'])}</span>#{context == :cross ? '<br><span class="role">请求归属：' + escape_html(record['requested_window']) + '</span>' : ''}</td>
          <td class="url"><code>#{escape_html(record['requested_url'])}</code>#{record['actual_url'] && record['actual_url'] != record['requested_url'] ? "<br><span class=\"role\">最终地址：</span><code>#{escape_html(record['actual_url'])}</code>" : ''}</td>
          <td><span class="status #{record['ok'] ? 'ok' : 'err'}">#{escape_html(status)}</span><br><span class="role">#{escape_html(record['completed_at'])}</span></td>
          <td>#{declared_text}</td>
          <td>#{body_link_html}#{raw_details}</td>
        </tr>
      ROW
    end

    def content_groups_section(entry)
      return '' unless entry && entry.content_groups.any?
      blocks = entry.content_groups.map do |group|
        rows = group.rows || []
        next '' if rows.empty?
        items = rows.map do |row|
          "<tr><td>#{escape_html(row['label'] || row['key'])}</td><td class=\"num\">#{escape_html(format_quantity(row['quantity']))} #{escape_html(row['unit'] || '')}</td></tr>"
        end.join
        <<~HTML
          <div class="content-group">
            <h3>内容指纹 <code>#{escape_html((group.fingerprint || '')[0, 26])}…</code> · 来源序号 #{group.source_seqs.inspect}</h3>
            <table class="mini"><thead><tr><th>库存项</th><th>数量</th></tr></thead><tbody>#{items}</tbody></table>
          </div>
        HTML
      end.join("\n")
      <<~HTML
        <section class="panel">
          <h2>入账的正式内容</h2>
          <div class="content-groups">#{blocks}</div>
        </section>
      HTML
    end

    def timeline_section(result)
      events = result.instance_variable_get(:@timeline) || []
      return '' if events.empty?
      items = events.map do |event|
        "<li><time>#{escape_html(event['at'])}</time> <span class=\"event-type\">#{escape_html(event['type'])}</span> #{escape_html(event['message'])}</li>"
      end.join("\n")
      <<~HTML
        <section class="panel">
          <h2>本窗历史时间线</h2>
          <ul class="timeline">#{items}</ul>
          <p class="hint">完整逐窗事件流见 <code>history/#{Codes.slug(result.key)}.jsonl</code>，可独立打开。</p>
        </section>
      HTML
    end

    def union_rows(groups)
      order = []
      labels = {}
      groups.each do |group|
        (group['content_rows'] || []).each do |row|
          key = row['key'].to_s
          unless order.include?(key)
            order << key
            labels[key] = row['label'] || key
          end
        end
      end
      order.map do |key|
        values = {}
        units = {}
        groups.each do |group|
          row = (group['content_rows'] || []).find { |r| r['key'].to_s == key }
          values[group['fingerprint']] = row ? row['quantity'] : nil
          units[group['fingerprint']] = row ? row['unit'] : nil
        end
        distinct = values.values.map { |v| v.to_s }.uniq
        { key: key, label: labels[key], values_by_group: values, unit_by_group: units, distinct: distinct }
      end
    end

    def conflict_diffs(result)
      rows = union_rows(result.conflict['groups'] || [])
      rows.select { |row| row[:distinct].size > 1 }.map do |row|
        { label: row[:label], values: row[:values_by_group].values.map { |v| format_quantity(v) } }
      end
    end

    def format_quantity(value)
      return '—' if value.nil?
      return value.to_i.to_s if value.is_a?(Float) && value == value.to_i
      value.to_s
    end

    def body_link(body_file, _window_key)
      return '#' unless body_file
      File.join('..', body_file)
    end

    STYLES = <<~CSS
      :root { --ink:#1f2937; --muted:#6b7280; --line:#e5e7eb; --bg:#f8fafc; --ok:#15803d; --ok-bg:#dcfce7; --conf:#b91c1c; --conf-bg:#fee2e2; --prior:#1d4ed8; --prior-bg:#dbeafe; --warn:#b45309; --warn-bg:#fef3c7; }
      * { box-sizing: border-box; }
      body { margin:0; font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif; color:var(--ink); background:var(--bg); line-height:1.6; }
      .page { max-width:1080px; margin:0 auto; padding:32px 24px 64px; }
      .page-header h1 { font-size:28px; margin:8px 0 4px; display:flex; align-items:center; gap:12px; flex-wrap:wrap; }
      .crumbs { font-size:13px; color:var(--muted); }
      .crumbs a { color:var(--prior); text-decoration:none; }
      .meta { color:var(--muted); font-size:13px; margin:4px 0 0; }
      code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size:12.5px; background:#eef2ff; padding:1px 5px; border-radius:4px; word-break:break-all; }
      .badge { display:inline-block; font-size:13px; font-weight:600; padding:3px 10px; border-radius:999px; white-space:nowrap; }
      .badge-ok { color:var(--ok); background:var(--ok-bg); }
      .badge-conflict { color:var(--conf); background:var(--conf-bg); }
      .badge-prior { color:var(--prior); background:var(--prior-bg); }
      .badge-warn { color:var(--warn); background:var(--warn-bg); }
      .banner { border-radius:12px; padding:16px 20px; margin:20px 0; border:1px solid; }
      .banner h2 { margin:0 0 6px; font-size:18px; }
      .banner p { margin:0; }
      .banner-conflict { background:var(--conf-bg); border-color:#fca5a5; }
      .banner-ok { background:var(--ok-bg); border-color:#86efac; }
      .banner-prior { background:var(--prior-bg); border-color:#93c5fd; }
      .banner-warn { background:var(--warn-bg); border-color:#fcd34d; }
      .panel { background:#fff; border:1px solid var(--line); border-radius:12px; padding:18px 20px; margin:18px 0; overflow-x:auto; }
      .panel h2 { font-size:17px; margin:0 0 12px; }
      table { border-collapse:collapse; width:100%; font-size:13.5px; }
      th, td { border:1px solid var(--line); padding:8px 10px; text-align:left; vertical-align:top; }
      th { background:#f1f5f9; font-weight:600; }
      .num { text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }
      .url code { background:transparent; padding:0; color:#1e3a8a; }
      .url-cell { display:inline-block; max-width:260px; }
      .role { color:var(--muted); font-size:12px; }
      .fp { color:var(--muted); }
      .status.ok { color:var(--ok); font-weight:700; }
      .status.err { color:var(--conf); font-weight:700; }
      tr.diff-row td { background:#fff1f2; }
      tr.diff-row .row-label { font-weight:700; }
      .diff-mark { color:var(--conf); font-weight:700; text-align:center; }
      .mismatch-row { background:#fffbeb; }
      .compare th { min-width:180px; }
      .mini { margin-top:8px; }
      .content-groups { display:grid; grid-template-columns:repeat(auto-fit, minmax(260px,1fr)); gap:16px; }
      .content-group h3 { font-size:14px; margin:0 0 8px; word-break:break-all; }
      .timeline { list-style:none; margin:0; padding:0; }
      .timeline li { padding:6px 0; border-bottom:1px dashed var(--line); font-size:13.5px; }
      .timeline time { color:var(--muted); font-variant-numeric:tabular-nums; margin-right:8px; }
      .event-type { display:inline-block; min-width:132px; font-weight:600; color:#334155; }
      .hint { color:var(--muted); font-size:12.5px; margin:10px 0 0; }
      .cards { display:grid; grid-template-columns:repeat(auto-fit, minmax(280px,1fr)); gap:18px; margin:24px 0; }
      .card { display:block; background:#fff; border:1px solid var(--line); border-left:6px solid var(--line); border-radius:14px; padding:18px 20px; text-decoration:none; color:inherit; transition:box-shadow .15s, transform .15s; }
      .card:hover { box-shadow:0 8px 24px rgba(15,23,42,.10); transform:translateY(-2px); }
      .card.badge-ok { border-left-color:var(--ok); }
      .card.badge-conflict { border-left-color:var(--conf); }
      .card.badge-prior { border-left-color:var(--prior); }
      .card-head { display:flex; justify-content:space-between; align-items:center; gap:8px; }
      .card-title { font-size:20px; font-weight:700; }
      .card-key { margin:8px 0; }
      .card-detail { font-size:13.5px; color:#374151; min-height:42px; }
      .card-link { color:var(--prior); font-size:13.5px; font-weight:600; margin:8px 0 0; }
      .checklist { list-style:none; padding:0; margin:0; display:grid; grid-template-columns:repeat(auto-fit,minmax(320px,1fr)); gap:8px; }
      .checklist li { font-size:14px; }
      .checklist .mark { display:inline-block; width:20px; font-weight:800; }
      .checklist li.ok .mark { color:var(--ok); }
      .checklist li.bad .mark { color:var(--conf); }
      .page-footer { margin-top:28px; color:var(--muted); font-size:12.5px; border-top:1px solid var(--line); padding-top:14px; }
      details.raw-body { margin-top:6px; }
      details.raw-body pre { max-height:220px; overflow:auto; background:#0f172a; color:#e2e8f0; padding:10px; border-radius:8px; font-size:12px; }
    CSS
  end
end
