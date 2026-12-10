# frozen_string_literal: true

require 'json'
require 'time'

module DailyInventory
  class RunResult
    attr_reader :config, :output_dir, :transport, :records, :reconciliation,
                :store, :summary, :timelines

    def initialize(config:, output_dir:, transport:, records:, reconciliation:,
                   store:, summary:, timelines:)
      @config = config
      @output_dir = output_dir
      @transport = transport
      @records = records
      @reconciliation = reconciliation
      @store = store
      @summary = summary
      @timelines = timelines
    end

    def window_result(key)
      reconciliation.window_results.find { |result| result.key == key }
    end

    def conflict?
      reconciliation.ledger.entries.any?(&:conflict?)
    end

    def unresolved?
      reconciliation.window_results.any? { |result| result.status == 'unresolved' || result.status == 'no_official_content' }
    end
  end

  class Runner
    def initialize(config, output_dir, transport: nil)
      @config = config.is_a?(String) ? JSON.parse(File.read(config)) : config
      @output_dir = output_dir
      @transport = transport || HttpartyTransport.new
      @factory = EvidenceFactory.new
      @store = ArtifactStore.new(output_dir)
      @bodies = {}
      @timelines = Hash.new { |hash, key| hash[key] = [] }
    end

    def run!
      records = execute_plan
      reconciliation = Reconciler.new.reconcile(@config['windows'], records)
      annotate_timelines(reconciliation)

      @store.write_ledger(reconciliation.ledger)
      @store.write_run_evidence(@config, records, @transport)

      reconciliation.window_results.each do |result|
        @store.write_window(result, bodies: @bodies, timeline: @timelines[result.key])
      end

      summary = build_summary(reconciliation, records)
      @store.write_summary(summary, reconciliation.window_results)

      RunResult.new(
        config: @config, output_dir: @output_dir, transport: @transport,
        records: records, reconciliation: reconciliation, store: @store,
        summary: summary, timelines: @timelines
      )
    end

    private

    def execute_plan
      records = []
      @config['windows'].each do |window|
        key = window['key']
        timeline(key) << event('window_started', "开始处理窗口 #{window['label'] || key}")

        if window['predelivered']
          records << load_predelivered(window, key)
        end

        Array(window['sources']).each_with_index do |source, index|
          records << execute_source(window, source, index)
        end
      end
      records
    end

    def load_predelivered(window, key)
      spec = window['predelivered']
      body = spec['body']
      body = JSON.generate(body, ascii_only: false) unless body.is_a?(String)

      record = @factory.build_predelivered(spec.merge('window_key' => key), body)
      @store.persist_predelivered(record, body)
      @bodies[record.seq] = body

      timeline(key) << event(
        'predelivered_reused',
        "沿用旧站已交付结果，不发起额外请求；保留实际请求地址 #{record.requested_url} 与正文声明 #{record.declaration&.date_label}"
      )
      record
    end

    def execute_source(window, source, index)
      key = window['key']
      request = FetchRequest.new(
        url: source['url'],
        method: source['method'] || 'GET',
        headers: source['headers'] || {},
        tag: source['tag'] || "#{key}:#{source['station']}:#{index + 1}",
        window_key: key,
        station: source['station'],
        role: source['role']
      )

      timeline(key) << event('request_planned',
                             "#{source['station']} / #{source['role']} 请求 #{request.log_line}")

      outcome = @transport.fetch(request)
      record = @factory.build(request, outcome, @transport.class.name)
      @store.persist_fetch(record, outcome.body.to_s)
      @bodies[record.seq] = outcome.body.to_s

      if record.ok
        timeline(key) << event('response_received',
                               "HTTP #{record.status}，实际地址 #{record.actual_url}，正文 #{record.body_bytes} 字节")
      else
        timeline(key) << event('transport_error', "请求失败：#{record.error}")
      end

      if record.declaration&.declared_window_key
        timeline(key) << event(
          'body_declaration_classified',
          "正文声明 #{record.declaration.region_label}·#{record.declaration.date_label}（键 #{record.declared_key}），内容指纹 #{record.content_fingerprint[0, 19]}…"
        )
      else
        timeline(key) << event('body_declaration_missing', '正文未声明可识别的地区/日期')
      end

      record
    end

    def annotate_timelines(reconciliation)
      reconciliation.window_results.each do |result|
        timeline(result.key) << event('reconciled',
                                       "对账状态 #{result.status}（#{result.status_label}）；窗口键 #{result.key} 账本唯一一条")
        result.misdeclared.each do |mismatch|
          timeline(result.key) << event(
            'declaration_mismatch_recorded',
            "请求地址 #{mismatch['requested_url']} 的正文实际声明 #{mismatch['declared_label']}，未按请求窗口入账"
          )
        end
        result.cross_arrivals.each do |arrival|
          timeline(result.key) << event(
            'cross_window_arrival_evidence',
            "序号 #{arrival['seq']} 来自 #{arrival['station']} 面向 #{arrival['requested_window']} 的请求，正文声明本窗，仅作佐证"
          )
        end
        if result.conflict
          timeline(result.key) << event(
            'conflict_raised',
            "检出 #{result.conflict['groups'].size} 种不同正式内容；全部候选并列保留，不按响应先后选取，账本仅一条冲突记录"
          )
        elsif result.status == 'deduplicated'
          timeline(result.key) << event('deduplicated', '多份一致内容指纹相同，去重后只入账一次')
        elsif result.status == 'settled'
          timeline(result.key) << event('settled', '单一来源正常结清')
        end
      end
    end

    def build_summary(reconciliation, records)
      results = reconciliation.window_results
      ledger = reconciliation.ledger
      by_key = results.to_h { |result| [result.key, result] }

      monday = by_key['jia-monday']
      tuesday = by_key['jia-tuesday']
      yi = by_key['yi-tuesday']
      jia_tue_entry = ledger.entry_for('jia-tuesday')

      history_files_ok = results.all? do |result|
        path = File.join(@store.root, 'history', "#{Codes.slug(result.key)}.jsonl")
        next false unless File.file?(path)
        File.readlines(path, chomp: true).all? { |line| !line.empty? && JSON.parse(line) }
      end

      evidence_complete = records.select(&:request_performed).all? do |record|
        record.requested_url && record.declaration&.date && record.body_file && File.file?(File.join(@store.root, record.body_file))
      end

      invariants = {
        'jia_monday_no_extra_request' => !monday.nil? && monday.request_count.zero?,
        'jia_tuesday_booked_once' => !jia_tue_entry.nil? && ledger.keys.count('jia-tuesday') == 1 && jia_tue_entry.booking_count == 1,
        'jia_tuesday_conflict_visible' => !tuesday.nil? && tuesday.status == 'conflict' &&
                                          jia_tue_entry&.content_groups&.size == 2 &&
                                          (tuesday.conflict&.dig('groups')&.size || 0) == 2,
        'conflict_not_masked_by_order' => jia_tue_entry&.conflict? && jia_tue_entry.resolution.nil?,
        'yi_tuesday_settled' => !yi.nil? && %w[settled deduplicated].include?(yi.status) &&
                                 yi.ledger_entry&.sources&.any? { |source| source.station == 'old' },
        'evidence_url_and_body_date_kept' => evidence_complete,
        'histories_independently_openable' => history_files_ok &&
                                              results.all? { |result| File.file?(File.join(@store.root, 'windows', "#{Codes.slug(result.key)}.html")) }
      }

      {
        'scenario' => @config['scenario_id'] || @config['name'],
        'generated_at' => @store.generated_at,
        'output_dir' => @store.root,
        'window_count' => results.size,
        'ledger_entry_count' => ledger.size,
        'request_count' => @transport.requests.size,
        'request_urls' => @transport.request_urls,
        'window_results' => results.map(&:to_h),
        'ledger' => ledger.to_h,
        'anomalies' => reconciliation.anomalies,
        'invariants' => invariants,
        'all_invariants_held' => invariants.values.all?
      }
    end

    def timeline(key)
      @timelines[key]
    end

    def event(type, message)
      { 'at' => Time.now.utc.iso8601(3), 'type' => type, 'message' => message }
    end
  end
end
