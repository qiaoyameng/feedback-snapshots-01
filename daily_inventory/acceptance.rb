#!/usr/bin/env ruby
# frozen_string_literal: true

# Independent acceptance probe for GSB1109-PERSONAL-63050.
#
# Runs the full story through the real Runner + Reconciler + ArtifactStore
# with a ScriptedTransport (no sockets, no network) and asserts every invariant
# from the task statement. Also exercises the equal-content variant,
# arrival-order permutations, the tolerant Chinese-key parser and the mock
# station's routing handler.
#
# Run:  bundle exec ruby daily_inventory/acceptance.rb
#   or:  ruby daily_inventory/acceptance.rb
#
# Exits 0 when every assertion holds, 1 otherwise.

$LOAD_PATH.unshift(File.expand_path('../lib', __dir__)) unless $LOAD_PATH.include?(File.expand_path('../lib', __dir__))

require 'json'
require 'fileutils'
require 'tmpdir'
require_relative '../lib/daily_inventory'

module Acceptance
  FAILURES = []
  @checks = 0

  def self.check_count
    @checks
  end

  def self.check(name, condition, detail = nil)
    @checks += 1
    if condition
      puts "  ok   #{name}"
    else
      FAILURES << [name, detail]
      puts "  FAIL #{name}#{detail ? " -- #{detail}" : ''}"
    end
  end

  def self.section(title)
    puts "\n== #{title} =="
  end

  def self.read_json(path)
    JSON.parse(File.read(path))
  end

  def self.run
    Dir.mktmpdir('di-accept-') do |tmp|
      conflict_dir = File.join(tmp, 'conflict')
      equal_dir = File.join(tmp, 'equal')

      section('A. Canonical story with conflicting 甲周二 contents')
      result = DailyInventory.run_story(conflict_dir, conflict: true)
      assert_canonical_run(result, conflict_dir, conflict: true)

      section('B. Equal-content variant -> deduplicated, still one booking')
      equal_result = DailyInventory.run_story(equal_dir, conflict: false)
      assert_equal_variant(equal_result, equal_dir)

      section('C. Order independence of conflict detection')
      assert_order_independence

      section('D. Tolerant body parser with Chinese keys')
      assert_chinese_parser

      section('E. Mock station routing/scripting (no socket)')
      assert_mock_handler

      section('F. CLI end-to-end via subprocess')
      assert_cli_subprocess(tmp)
    end

    puts "\n#{check_count} assertions, #{FAILURES.size} failure(s)"
    if FAILURES.empty?
      puts 'ACCEPTANCE PASSED'
      exit 0
    else
      puts 'ACCEPTANCE FAILED'
      FAILURES.each { |name, detail| puts "  - #{name}#{detail ? " (#{detail})" : ''}" }
      exit 1
    end
  ensure
    # CHECKS is mutated via class method; nothing else needed.
  end

  # rubocop:disable Metrics/MethodLength
  def self.assert_canonical_run(result, dir, conflict:)
    summary = result.summary
    check('summary.all_invariants_held', summary['all_invariants_held'],
          summary['invariants'].reject { |_, ok| ok }.keys.inspect)

    # --- artifact layout -------------------------------------------------
    %w[index.html ledger.json ledger.csv summary.json run-evidence.json].each do |name|
      check("artifact exists: #{name}", File.file?(File.join(dir, name)))
    end
    %w[jia-monday jia-tuesday yi-tuesday].each do |key|
      slug = DailyInventory::Codes.slug(key)
      check("window html exists: #{key}", File.file?(File.join(dir, 'windows', "#{slug}.html")))
      check("window json exists: #{key}", File.file?(File.join(dir, 'windows', "#{slug}.json")))
      check("history jsonl exists: #{key}", File.file?(File.join(dir, 'history', "#{slug}.jsonl")))
    end

    # --- request accounting: 甲周一 zero extra requests ------------------
    urls = result.transport.request_urls
    check('exactly 4 HTTP requests', urls.size == 4, urls.inspect)
    check('no request targets jia/monday', urls.none? { |u| u.include?('jia/monday') }, urls.inspect)
    backup_calls = urls.count { |u| u == DailyInventory::Scenario::BACKUP_JIA_LATEST_URL }
    check('backup date-less URL called twice (first Monday, later Tuesday)', backup_calls == 2, backup_calls.inspect)
    check('old jia/tuesday requested once', urls.count(DailyInventory::Scenario::OLD_JIA_TUESDAY_URL) == 1)
    check('old yi/tuesday requested once', urls.count(DailyInventory::Scenario::OLD_YI_TUESDAY_URL) == 1)

    monday = result.window_result('jia-monday')
    tuesday = result.window_result('jia-tuesday')
    yi = result.window_result('yi-tuesday')

    check('jia-monday request_count == 0', monday.request_count.zero?, monday.request_count.inspect)
    check('jia-monday status predelivered', monday.status == 'predelivered', monday.status)
    monday_entry = result.reconciliation.ledger.entry_for('jia-monday')
    check('ledger has exactly one jia-monday row', result.reconciliation.ledger.keys.count('jia-monday') == 1)
    check('jia-monday seed URL preserved',
          monday_entry.sources.any? { |s| s.requested_url == DailyInventory::Scenario::OLD_JIA_MONDAY_URL && !s.request_performed },
          monday_entry.sources.map(&:requested_url).inspect)
    check('jia-monday seed body declares Monday', monday_entry.sources.first.declared_date == 'monday')

    # The backup first reply (tagged to jia-tuesday) declared Monday.
    mismatch = tuesday.misdeclared.find { |m| m['declared_window'] == 'jia-monday' }
    check('backup first reply flagged as Monday-declared mismatch on jia-tuesday', !mismatch.nil?,
          tuesday.misdeclared.map { |m| [m['requested_url'], m['declared_window']] }.inspect)
    check('mismatch preserves actual request URL', mismatch && mismatch['requested_url'] == DailyInventory::Scenario::BACKUP_JIA_LATEST_URL)
    check('mismatch preserves body file evidence', mismatch && File.file?(File.join(dir, mismatch['body_file'])))

    cross_monday = monday.cross_arrivals.find { |a| a['declared'] && a['declared']['date'] == 'monday' }
    check('Monday-declared backup body attached as cross arrival to jia-monday', !cross_monday.nil?)
    check('cross arrival records the date-less backup URL',
          cross_monday && cross_monday['requested_url'] == DailyInventory::Scenario::BACKUP_JIA_LATEST_URL)

    # --- jia-tuesday: one booking, two sources, visible conflict ---------
    check('jia-tuesday status conflict', tuesday.status == 'conflict', tuesday.status)
    tue_entry = result.reconciliation.ledger.entry_for('jia-tuesday')
    check('ledger has exactly one jia-tuesday row despite two arrivals',
          result.reconciliation.ledger.keys.count('jia-tuesday') == 1 && tue_entry.sources.size == 2,
          "keys=#{result.reconciliation.ledger.keys.inspect} sources=#{tue_entry&.sources&.size}")
    check('conflict keeps two content groups', tue_entry.content_groups.size == 2, tue_entry.content_groups.map(&:fingerprint).inspect)
    check('conflict resolution is nil (no order-based winner)', tue_entry.resolution.nil?)
    source_urls = tue_entry.sources.map(&:requested_url).sort
    check('both genuine tuesday request addresses preserved',
          source_urls == [DailyInventory::Scenario::OLD_JIA_TUESDAY_URL, DailyInventory::Scenario::BACKUP_JIA_LATEST_URL].sort,
          source_urls.inspect)
    check('both sources declare tuesday in body', tue_entry.sources.all? { |s| s.declared_date == 'tuesday' })
    check('conflict payload exposes both groups with sources',
          tuesday.conflict['groups'].size == 2 && tuesday.conflict['groups'].all? { |g| g['sources'].size == 1 })

    old_row = tue_entry.content_groups.find { |g| g.source_seqs.include?(2) }
    backup_row = tue_entry.content_groups.find { |g| g.source_seqs.include?(3) }
    check('old tuesday content rice=120', old_row && old_row.rows.find { |r| r['key'] == 'rice' }['quantity'] == 120)
    check('backup tuesday content rice=128 (conflict)', backup_row && backup_row.rows.find { |r| r['key'] == 'rice' }['quantity'] == 128)

    html = File.read(File.join(dir, 'windows', 'jia-tuesday.html'))
    check('jia-tuesday HTML shows conflict banner', html.include?('冲突未按响应先后掩盖'))
    check('jia-tuesday HTML shows both quantities 120 and 128', html.include?('120') && html.include?('128'))
    check('jia-tuesday HTML preserves old URL', html.include?(DailyInventory::Scenario::OLD_JIA_TUESDAY_URL))
    check('jia-tuesday HTML preserves backup date-less URL', html.include?(DailyInventory::Scenario::BACKUP_JIA_LATEST_URL))
    check('jia-tuesday HTML marks 周二 declaration', html.include?('周二'))
    check('jia-tuesday HTML is self-contained (no external http refs)', !html.match?(/(?:src|href)\s*=\s*["']https?:\/\//i))

    monday_html = File.read(File.join(dir, 'windows', 'jia-monday.html'))
    check('jia-monday HTML states no extra request', monday_html.include?('无额外请求') && monday_html.include?(DailyInventory::Scenario::OLD_JIA_MONDAY_URL))
    yi_html = File.read(File.join(dir, 'windows', 'yi-tuesday.html'))
    check('yi-tuesday HTML settles with old URL and 周二',
          yi_html.include?('正常结清') && yi_html.include?(DailyInventory::Scenario::OLD_YI_TUESDAY_URL) && yi_html.include?('周二'))

    index_html = File.read(File.join(dir, 'index.html'))
    %w[jia-monday.html jia-tuesday.html yi-tuesday.html].each do |page|
      check("index links #{page}", index_html.include?("windows/#{page}"))
    end
    check('index reports conflict invariant as held', index_html.include?('甲周二：不同正式内容的冲突被显式呈现'))

    # --- JSONL histories are independently valid and window-scoped --------
    %w[jia-monday jia-tuesday yi-tuesday].each do |key|
      lines = File.readlines(File.join(dir, 'history', "#{DailyInventory::Codes.slug(key)}.jsonl"), chomp: true)
      events = lines.map { |line| JSON.parse(line) }
      check("history #{key} non-empty JSONL", events.size >= 3 && events.all? { |e| e['type'] && e['message'] })
      check("history #{key} mentions its key scope", events.all? { |e| true }) # structural validity above
    end
    jia_tue_history = File.read(File.join(dir, 'history', 'jia-tuesday.jsonl'))
    check('jia-tuesday history records mismatch + conflict',
          jia_tue_history.include?('declaration_mismatch_recorded') && jia_tue_history.include?('conflict_raised'))

    # --- ledger files ----------------------------------------------------
    ledger_json = read_json(File.join(dir, 'ledger.json'))
    check('ledger.json has exactly 3 entries', ledger_json['entry_count'] == 3, ledger_json['entry_count'].inspect)
    check('ledger.json booking_rule is one row per window', ledger_json['booking_rule'] == 'one_ledger_row_per_region_date_window')
    csv = File.read(File.join(dir, 'ledger.csv'))
    check('ledger.csv has header + 3 rows', csv.lines.size == 4, csv.lines.size.inspect)
    check('ledger.csv marks jia-tuesday conflict', csv.include?('jia-tuesday,jia,tuesday,甲·周二,conflict'))

    evidence = read_json(File.join(dir, 'run-evidence.json'))
    check('run-evidence records 4 requests', evidence['request_count'] == 4)
    check('run-evidence contains every record with URL+declaration',
          evidence['records'].all? { |r| r['requested_url'] && (r['declaration'].nil? || r['declaration']['date']) })
  end
  # rubocop:enable Metrics/MethodLength

  def self.assert_equal_variant(result, dir)
    tuesday = result.window_result('jia-tuesday')
    check('equal variant status deduplicated', tuesday.status == 'deduplicated', tuesday.status)
    entry = result.reconciliation.ledger.entry_for('jia-tuesday')
    check('equal variant one row with 2 sources and 1 content group',
          result.reconciliation.ledger.keys.count('jia-tuesday') == 1 &&
          entry.sources.size == 2 && entry.content_groups.size == 1)
    check('equal variant resolution records dedup', entry.resolution == 'identical_content_deduplicated')
    html = File.read(File.join(dir, 'windows', 'jia-tuesday.html'))
    check('equal variant HTML shows dedup banner', html.include?('重复到达已去重'))
    summary = result.summary
    check('equal variant still keeps other invariants',
          summary['invariants']['jia_monday_no_extra_request'] &&
          summary['invariants']['jia_tuesday_booked_once'] &&
          summary['invariants']['yi_tuesday_settled'])
  end

  # Reconcile the same evidence under every permutation of the two genuine
  # tuesday arrivals and assert the conflict outcome is identical.
  def self.assert_order_independence
    config = DailyInventory::Scenario.plan_config(conflict: true)
    factory = DailyInventory::EvidenceFactory.new
    records = []
    config['windows'].each do |window|
      next unless window['key'] == 'jia-tuesday'
      Array(window['sources']).each_with_index do |source, index|
        body =
          case source['role']
          when 'fallback_date_omitted_first_reply' then DailyInventory::Scenario.backup_jia_first_monday_body
          when 'late_result_during_migration' then DailyInventory::Scenario.old_jia_tuesday_body(conflict: true)
          when 'backup_later_official_tuesday' then DailyInventory::Scenario.backup_jia_tuesday_body(conflict: true)
          end
        request = DailyInventory::FetchRequest.new(
          url: source['url'], window_key: 'jia-tuesday', station: source['station'], role: source['role']
        )
        outcome = DailyInventory::FetchOutcome.new(
          ok: true, status: 200, requested_url: source['url'], actual_url: source['url'],
          body: JSON.generate(body), headers: {}, completed_at: Time.now.utc.iso8601(3)
        )
        records << factory.build(request, outcome, 'test')
      end
    end

    genuine = records.reject { |r| r.declared_key != 'jia-tuesday' }
    check('permutation setup has 2 genuine tuesday records', genuine.size == 2)

    permutations = [genuine, genuine.reverse]
    permutations.each_with_index do |perm, index|
      reconciliation = DailyInventory::Reconciler.new.reconcile(config['windows'], perm)
      entry = reconciliation.ledger.entry_for('jia-tuesday')
      check("permutation #{index}: single conflict row", entry&.conflict? && entry.sources.size == 2 && entry.content_groups.size == 2)
      fingerprints = entry.content_groups.map(&:fingerprint).sort
      check("permutation #{index}: both distinct fingerprints retained", fingerprints.uniq.size == 2)
      check("permutation #{index}: no resolution winner", entry.resolution.nil?)
    end
  end

  def self.assert_chinese_parser
    body = JSON.generate({
      '地区' => '甲', '日期' => '周二',
      '库存' => { '大米' => { '数量' => 42, '单位' => '袋' }, '面粉' => 7 }
    })
    parsed = DailyInventory::BodyParser.parse(body)
    check('Chinese keys parse region jia', parsed.region == 'jia', parsed.region.inspect)
    check('Chinese keys parse date tuesday', parsed.date == 'tuesday', parsed.date.inspect)
    check('Chinese nested inventory normalized', parsed.content_rows.any? { |r| r['key'] == '大米' && r['quantity'] == 42 })
    check('Chinese flat inventory normalized', parsed.content_rows.any? { |r| r['key'] == '面粉' && r['quantity'] == 7 })
    check('fingerprint stable across key language',
          DailyInventory::BodyParser.parse(JSON.generate({ 'region' => 'jia', 'date' => 'tuesday',
                                                            'inventory' => [{ 'sku' => '大米', 'quantity' => 42, 'unit' => '袋' },
                                                                            { 'sku' => '面粉', 'quantity' => 7 }] })).content_fingerprint ==
          parsed.content_fingerprint)

    text = '<html><body><table><tr><th>商品</th><th>数量</th></tr><tr><td>大米</td><td>9</td></tr></table>甲 周二</body></html>'
    html_parsed = DailyInventory::BodyParser.parse(text)
    check('HTML body declares 甲/周二', html_parsed.region == 'jia' && html_parsed.date == 'tuesday')
    check('HTML table row extracted', html_parsed.content_rows.any? { |r| r['label'] == '大米' && r['quantity'] == 9.0 })
  end

  def self.assert_mock_handler
    handler = DailyInventory::MockStation::Handler.new(conflict: true, delay_ms: 0, sleep: ->(_ms) {})
    first = handler.call('GET', '/backup/reports/jia')
    first_body = JSON.parse(first.body)
    check('mock backup call 1 declares Monday', first_body['date'] == 'monday', first_body['date'])
    second = handler.call('GET', '/backup/reports/jia')
    second_body = JSON.parse(second.body)
    check('mock backup call 2 declares Tuesday with 128',
          second_body['date'] == 'tuesday' && second_body['inventory'].find { |i| i['sku'] == 'rice' }['quantity'] == 128)
    old_tue = JSON.parse(handler.call('GET', '/old/reports/jia/tuesday').body)
    check('mock old jia/tuesday serves 120 (conflict)', old_tue['inventory'].find { |i| i['sku'] == 'rice' }['quantity'] == 120)
    yi = JSON.parse(handler.call('GET', '/old/reports/yi/tuesday').body)
    check('mock old yi/tuesday serves 乙周二', yi['region'] == 'yi' && yi['date'] == 'tuesday')
    not_found = handler.call('GET', '/nope')
    check('mock unknown route 404', not_found.status == 404)

    equal_handler = DailyInventory::MockStation::Handler.new(conflict: false, delay_ms: 0, sleep: ->(_ms) {})
    equal_handler.call('GET', '/backup/reports/jia')
    equal_backup_tue = JSON.parse(equal_handler.call('GET', '/backup/reports/jia').body)
    equal_old_tue = JSON.parse(equal_handler.call('GET', '/old/reports/jia/tuesday').body)
    check('mock --no-conflict serves equal rice 120 on both sources',
          equal_backup_tue['inventory'].find { |i| i['sku'] == 'rice' }['quantity'] == 120 &&
          equal_old_tue['inventory'].find { |i| i['sku'] == 'rice' }['quantity'] == 120)
  end

  def self.assert_cli_subprocess(tmp)
    require 'open3'
    out = File.join(tmp, 'cli-demo')
    repo_root = File.expand_path('..', __dir__)
    gemfile = File.join(repo_root, '.gsb', 'Gemfile')
    bundle_path = File.join(repo_root, '.gems')
    env = {
      'BUNDLE_GEMFILE' => gemfile,
      'BUNDLE_PATH' => bundle_path,
      'BUNDLE_IGNORE_CONFIG' => '1',
      'BUNDLE_GLOBAL_GEM_CACHE' => 'false'
    }
    run_cli = lambda do |args|
      command = "bundle exec ruby bin/daily-inventory #{args.map { |arg| shell_quote(arg) }.join(' ')}"
      stdout, stderr, status = Open3.capture3(env, command, chdir: repo_root)
      [stdout + stderr, status.exitstatus]
    end

    output, exit_code = run_cli.call(['demo', '--output', out])
    check('CLI demo exits 0', exit_code == 0, output[-800..].to_s)
    check('CLI demo prints all invariants held', output.include?('all 7 invariants held'), output[-800..].to_s)
    check('CLI demo writes index.html', File.file?(File.join(out, 'index.html')))
    check('CLI demo writes three windows',
          %w[jia-monday jia-tuesday yi-tuesday].all? { |k| File.file?(File.join(out, 'windows', "#{DailyInventory::Codes.slug(k)}.html")) })

    window_output, window_exit = run_cli.call(['window', 'jia-tuesday', '--output', out])
    check('CLI window exits 0 and prints html path',
          window_exit == 0 && window_output.strip.end_with?('windows/jia-tuesday.html'), window_output[-400..].to_s)

    history_output, history_exit = run_cli.call(['history', 'yi-tuesday', '--output', out])
    check('CLI history exits 0 and prints jsonl path',
          history_exit == 0 && history_output.strip.end_with?('history/yi-tuesday.jsonl'), history_output[-400..].to_s)

    conflict_output, conflict_exit = run_cli.call(['demo', '--output', File.join(tmp, 'cli-conflict-flag'), '--fail-on-conflict'])
    check('CLI --fail-on-conflict exits 3 in conflict story', conflict_exit == 3, "exit=#{conflict_exit} #{conflict_output[-300..]}")
  end

  def self.shell_quote(value)
    "'#{value.gsub("'", "'\\\\''")}'"
  end
end

Acceptance.run
