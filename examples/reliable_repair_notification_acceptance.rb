#!/usr/bin/env ruby
# frozen-string-literal: true
#
# End-to-end acceptance scenario for the Sequel reliable_notifications
# extension.
#
# It reproduces the repair-backfill -> aggregation-job notification story:
#
#   1. A nested transaction releases its savepoint and the outer transaction
#      rolls back: neither the backfill fact nor the candidate notification
#      survives.
#   2. The same batch's v1 is committed for real; the local receiver applies
#      it and then "exits" before the acknowledgement is delivered (ack loss).
#   3. In the meantime the same batch commits v2 and a second repair batch
#      commits v1.
#   4. The publisher is restarted through its recovery entry: v1 is redelivered
#      with the original identity, the receiver answers "duplicate" (already
#      applied), then same-batch v2 is delivered.
#   5. While one batch's v1 is still unconfirmed (ack timed out), another batch
#      is delivered and applied normally; the gated v2 of the blocked batch
#      waits until v1 is confirmed.
#   6. An inner savepoint rolls back a candidate notification while the outer
#      transaction commits other facts: the candidate is never published.
#
# Three independent result ledgers are reconciled:
#   * 落库版本  - committed fact versions + outbox rows in the source database
#   * 实际投递  - ordered wire/channel deliveries (sender log + receiver log)
#   * 业务应用  - idempotent aggregation applications in the receiver database
#
# A real SQLite database is used for both sides (via the Fiddle-backed sqlite3
# shim when the sqlite3 gem is absent). The local receiver uses the scripted
# transport by default; pass --transport=tcp to exercise real loopback sockets
# (the script auto-selects TCP when bind(2) is permitted).

require 'json'
require 'digest'
require 'optparse'
require 'fileutils'

ROOT = File.expand_path('..', __dir__)
$LOAD_PATH.unshift(File.join(ROOT, 'lib')) unless $LOAD_PATH.include?(File.join(ROOT, 'lib'))

require_relative File.join(ROOT, 'spec/support/reliable_notifications/sqlite_shim_bootstrap')
DRIVER = ReliableNotificationSqliteBootstrap.load!
require 'sequel'
require_relative File.join(ROOT, 'lib/sequel/extensions/reliable_notifications')
require_relative File.join(ROOT, 'spec/support/reliable_notifications/scripted_receiver')

module Acceptance
  module_function

  RUNTIME_DIR = File.join(ROOT, '.gsb', 'tmp', 'reliable_notification_acceptance')
  SOURCE_DB = File.join(RUNTIME_DIR, 'source.sqlite3')
  RECEIVER_DB = File.join(RUNTIME_DIR, 'receiver.sqlite3')
  REPORT_JSON = File.join(RUNTIME_DIR, 'report.json')

  def parse_options
    options = { transport: 'auto' }
    OptionParser.new do |parser|
      parser.on('--transport=MODE', %w[auto inprocess tcp], 'Transport mode (auto|inprocess|tcp)') do |mode|
        options[:transport] = mode
      end
    end.parse!(ARGV)
    options[:transport] = 'inprocess' if options[:transport] == 'auto' && !ReliableNotificationHarness.tcp_available?
    options[:transport] = options[:transport].to_sym
    options
  end

  def banner(title)
    puts
    puts '=' * 78
    puts title
    puts '=' * 78
  end

  def digest_for(batch_key, version, repair_count, total_minutes)
    canonical = [batch_key, version, repair_count, total_minutes].join('|')
    "sha256:#{Digest::SHA256.hexdigest(canonical)}"
  end

  # A receiver generation: a durable ScriptedReceiver (real receiver DB) plus
  # the transport the publisher uses. Closing the session models the receiver
  # process exiting; a new session on the same DB models its restart.
  class ReceiverSession
    def initialize(log:, policy:, mode:, read_timeout:)
      @receiver = ReliableNotificationHarness::ScriptedReceiver.new(
        db_path: Acceptance::RECEIVER_DB, policy: policy, log: log
      )
      if mode == :tcp
        @server = ReliableNotificationHarness::TcpScriptedReceiver.new(@receiver)
        @transport = Sequel::ReliableNotifications::TcpTransport.new(
          '127.0.0.1', @server.port, connect_timeout: 5, read_timeout: read_timeout
        )
      else
        @transport = ReliableNotificationHarness::InProcessTransport.new(
          @receiver, log: log, read_timeout: read_timeout
        )
      end
    end

    attr_reader :receiver, :transport

    def close
      @server&.stop
      @receiver.close
    end
  end

  class Checker
    def initialize
      @checks = 0
      @failures = []
    end

    def check(name, condition, detail = nil)
      @checks += 1
      if condition
        puts "  PASS  #{name}"
      else
        @failures << { name: name, detail: detail }
        puts "  FAIL  #{name}#{detail ? " -- #{detail}" : ''}"
      end
      condition
    end

    def summary
      puts
      puts "Checks: #{@checks} run, #{@failures.length} failed"
      @failures
    end
  end

  def run
    options = parse_options
    FileUtils.rm_rf(RUNTIME_DIR)
    FileUtils.mkdir_p(RUNTIME_DIR)

    puts "Sequel #{Sequel::VERSION} | sqlite driver=#{DRIVER} (#{SQLite3::VERSION}) | transport=#{options[:transport]}"
    puts "runtime dir: #{RUNTIME_DIR}"

    checker = Checker.new
    log = ReliableNotificationHarness::DeliveryLog.new

    source = Sequel.connect("sqlite://#{SOURCE_DB}")
    source.extension :reliable_notifications
    source.create_table(:repair_facts, if_not_exists: true) do
      primary_key :id
      String :batch_key, size: 128, null: false
      Integer :version, null: false
      Integer :repair_count
      Integer :total_minutes
      String :digest, size: 128
      String :note, text: true
      DateTime :committed_at
      index [:batch_key, :version], unique: true, name: 'repair_facts_batch_version_uidx'
    end
    source.create_reliable_notification_tables!

    # Backfill one fact version and enqueue its notification in the SAME
    # transaction, so commit/rollback of the fact and the notification are
    # atomic.
    backfill = lambda do |batch_key, version, metrics, notification_id, note|
      digest = digest_for(batch_key, version, metrics[:repair_count], metrics[:total_minutes])
      payload = {
        'batch_key' => batch_key,
        'version' => version,
        'kind' => 'repair_backfilled',
        'fact' => {
          'batch_key' => batch_key,
          'version' => version,
          'repair_count' => metrics[:repair_count],
          'total_minutes' => metrics[:total_minutes],
          'digest' => digest
        },
        'note' => note
      }
      source.transaction do
        source[:repair_facts].insert(
          batch_key: batch_key, version: version,
          repair_count: metrics[:repair_count], total_minutes: metrics[:total_minutes],
          digest: digest, note: note, committed_at: Time.now.utc
        )
        source.reliable_notifications_outbox.enqueue(
          batch_key: batch_key, version: version, payload: payload,
          notification_id: notification_id
        )
      end
      digest
    end

    # ------------------------------------------------------------------
    # Phase 1: savepoint released, outer transaction rolled back.
    # ------------------------------------------------------------------
    banner('Phase 1  内层保存点已释放，外层回滚 -> 回填与候选通知都不存在')
    source.transaction do
      backfill.call('B-ROLLBACK-A', 1, { repair_count: 7, total_minutes: 120 },
                   'nid-rollback-a-v1', '第一次尝试：内层释放后外层回滚')
      source.transaction(savepoint: true) do
        # The inner block completes normally -> RELEASE SAVEPOINT.
        source[:repair_facts].where(batch_key: 'B-ROLLBACK-A').update(note: 'savepoint released')
      end
      raise Sequel::Rollback
    end
    checker.check('Phase1 回填事实 B-ROLLBACK-A@1 未落库',
                  source[:repair_facts].where(batch_key: 'B-ROLLBACK-A').count == 0)
    checker.check('Phase1 候选通知 nid-rollback-a-v1 不在 outbox',
                  source[:reliable_notifications].where(notification_id: 'nid-rollback-a-v1').count == 0)

    # ------------------------------------------------------------------
    # Phase 2: real commit of B1 v1; receiver applies then loses the ack.
    # ------------------------------------------------------------------
    banner('Phase 2  第二次实际提交 B1@v1；接收端处理后退出，确认丢失')
    policy_r1 = ReliableNotificationHarness::ReceiverPolicy.new([
      ['nid-b1-v1', 1, :drop]
    ])
    r1 = ReceiverSession.new(log: log, policy: policy_r1, mode: options[:transport], read_timeout: 5)

    b1v1_digest = backfill.call('B1', 1, { repair_count: 12, total_minutes: 340 },
                                'nid-b1-v1', '维修批 B1 第 1 版回填')

    p1 = source.reliable_notifications_publisher(r1.transport)
    events_p1 = p1.recover!
    e_b1v1_first = events_p1.find { |e| e.notification_id == 'nid-b1-v1' && e.attempt == 1 }
    checker.check('Phase2 首次投递 B1@v1 已实际发出',
                  e_b1v1_first && e_b1v1_first.outcome == :unacked,
                  events_p1.map { |e| [e.notification_id, e.attempt, e.outcome] }.inspect)
    checker.check('Phase2 发送端记录确认丢失(AckMissing)',
                  e_b1v1_first&.error&.include?('AckMissing'))
    checker.check('Phase2 接收端已持久化应用 B1@v1（处理先于确认）',
                  r1.receiver.summary_rows.any? { |r| r[:batch_key] == 'B1' && r[:version] == 1 },
                  r1.receiver.summary_rows.map { |r| [r[:batch_key], r[:version]] }.inspect)
    checker.check('Phase2 业务应用块仅执行 1 次',
                  r1.receiver.apply_call_count('B1', 1) == 1)
    outbox_b1v1 = source[:reliable_notifications][notification_id: 'nid-b1-v1']
    checker.check('Phase2 outbox 中 B1@v1 仍为未确认(in_flight, attempts=1)',
                  outbox_b1v1[:status] == 'in_flight' && outbox_b1v1[:attempts] == 1,
                  outbox_b1v1.values_at(:status, :attempts).inspect)
    r1.close # receiver process exits

    # ------------------------------------------------------------------
    # Phase 3: meanwhile B1 v2 and another batch B2 v1 commit.
    # ------------------------------------------------------------------
    banner('Phase 3  其间同一维修批提交 v2，另一维修批 B2 正常提交 v1')
    b1v2_digest = backfill.call('B1', 2, { repair_count: 18, total_minutes: 520 },
                                'nid-b1-v2', '维修批 B1 第 2 版回填')
    b2v1_digest = backfill.call('B2', 1, { repair_count: 5, total_minutes: 90 },
                                'nid-b2-v1', '另一维修批 B2 第 1 版回填')
    checker.check('Phase3 源库已有 B1@1/B1@2/B2@1 三个提交版本',
                  source[:repair_facts].where(batch_key: %w[B1 B2]).count == 3)
    checker.check('Phase3 outbox 有三条对应通知且 v2 尚待发布',
                  source[:reliable_notifications].where(notification_id: %w[nid-b1-v1 nid-b1-v2 nid-b2-v1]).count == 3 &&
                    source[:reliable_notifications][notification_id: 'nid-b1-v2'][:status] == 'pending')

    # ------------------------------------------------------------------
    # Phase 4: restart publisher (new recovery entry) + restart receiver.
    # ------------------------------------------------------------------
    banner('Phase 4  重启发布器恢复发布：v1 重复投递 -> 原身份返回已应用 -> 同批 v2')
    r2 = ReceiverSession.new(log: log, policy: ReliableNotificationHarness::ReceiverPolicy.new([]),
                             mode: options[:transport], read_timeout: 5)
    p2 = source.reliable_notifications_publisher(r2.transport)
    events_p2 = p2.recover!
    by_id_p2 = events_p2.group_by(&:notification_id)
    checker.check('Phase4 B1@v1 以原身份第 2 次投递(重复)',
                  by_id_p2['nid-b1-v1']&.first&.attempt == 2 &&
                    by_id_p2['nid-b1-v1']&.first&.outcome == :acked)
    checker.check('Phase4 接收端对 v1 重复投递返回 duplicate（按原身份已应用）',
                  by_id_p2['nid-b1-v1']&.first&.ack_status == 'duplicate',
                  by_id_p2['nid-b1-v1']&.map(&:ack_status).inspect)
    checker.check('Phase4 确认 v1 后才投递同批 v2',
                  by_id_p2['nid-b1-v2']&.first&.attempt == 1 &&
                    by_id_p2['nid-b1-v2']&.first&.outcome == :acked &&
                    by_id_p2['nid-b1-v2']&.first&.ack_status == 'applied')
    checker.check('Phase4 另一批 B2@v1 正常投递并应用',
                  by_id_p2['nid-b2-v1']&.first&.outcome == :acked &&
                    by_id_p2['nid-b2-v1']&.first&.ack_status == 'applied')
    checker.check('Phase4 B1@v1 业务应用仍只有 1 次（重复投递不重复应用）',
                  r2.receiver.apply_call_count('B1', 1) == 1)
    checker.check('Phase4 B1@v2 业务应用 1 次',
                  r2.receiver.apply_call_count('B1', 2) == 1)
    checker.check('Phase4 B2@v1 业务应用 1 次',
                  r2.receiver.apply_call_count('B2', 1) == 1)
    checker.check('Phase4 三条 outbox 通知均已 acked',
                  %w[nid-b1-v1 nid-b1-v2 nid-b2-v1].all? { |id| source[:reliable_notifications][notification_id: id][:status] == 'acked' })
    r2.close

    # ------------------------------------------------------------------
    # Phase 5: per-batch gate vs cross-batch independence.
    # ------------------------------------------------------------------
    banner('Phase 5  同批后版本不抢前版；等待 v1 时别的维修批照常到达')
    pb_v1_digest = backfill.call('B-BLOCK', 1, { repair_count: 3, total_minutes: 60 },
                                 'nid-pb-v1', '被阻塞批 PB v1（确认时序受控）')
    pb_v2_digest = backfill.call('B-BLOCK', 2, { repair_count: 4, total_minutes: 80 },
                                 'nid-pb-v2', '被阻塞批 PB v2（必须等待 v1 确认）')
    ob_v1_digest = backfill.call('B-OTHER', 1, { repair_count: 9, total_minutes: 200 },
                                 'nid-ob-v1', '独立维修批 OB v1（不应被阻塞）')

    policy_r3 = ReliableNotificationHarness::ReceiverPolicy.new([
      ['nid-pb-v1', 1, [:hold, 0.6]]
    ])
    r3 = ReceiverSession.new(log: log, policy: policy_r3, mode: options[:transport], read_timeout: 0.2)
    p3 = source.reliable_notifications_publisher(r3.transport)
    events_p3 = p3.recover!
    pbv1_p3 = events_p3.find { |e| e.notification_id == 'nid-pb-v1' }
    obv1_p3 = events_p3.find { |e| e.notification_id == 'nid-ob-v1' }
    pbv2_p3 = events_p3.find { |e| e.notification_id == 'nid-pb-v2' }
    checker.check('Phase5 PB@v1 首次投递等待确认超时(确认未取得)',
                  pbv1_p3 && pbv1_p3.outcome == :unacked && pbv1_p3.error&.include?('AckTimeout'),
                  events_p3.map { |e| [e.notification_id, e.outcome, e.error] }.inspect)
    checker.check('Phase5 PB@v2 未在 v1 待确认时被发送（同批有序闸门）', pbv2_p3.nil?)
    checker.check('Phase5 独立批 OB@v1 在 PB v1 等待期间正常投递成功',
                  obv1_p3 && obv1_p3.outcome == :acked && obv1_p3.ack_status == 'applied')
    checker.check('Phase5 OB@v1 已在接收端业务应用',
                  r3.receiver.apply_call_count('B-OTHER', 1) == 1)
    checker.check('Phase5 PB@v1 虽未确认，接收端已先完成应用（超时发生在确认回程）',
                  r3.receiver.apply_call_count('B-BLOCK', 1) == 1)
    checker.check('Phase5 outbox: PB@v1 仍 in_flight，PB@v2 仍 pending，OB@v1 acked',
                  source[:reliable_notifications][notification_id: 'nid-pb-v1'][:status] == 'in_flight' &&
                    source[:reliable_notifications][notification_id: 'nid-pb-v2'][:status] == 'pending' &&
                    source[:reliable_notifications][notification_id: 'nid-ob-v1'][:status] == 'acked')
    r3.close

    # Healthy recovery: PB v1 duplicate ack -> PB v2 proceeds.
    r4 = ReceiverSession.new(log: log, policy: ReliableNotificationHarness::ReceiverPolicy.new([]),
                             mode: options[:transport], read_timeout: 5)
    p4 = source.reliable_notifications_publisher(r4.transport)
    events_p4 = p4.recover!
    pbv1_p4 = events_p4.find { |e| e.notification_id == 'nid-pb-v1' }
    pbv2_p4 = events_p4.find { |e| e.notification_id == 'nid-pb-v2' }
    checker.check('Phase5 恢复后 PB@v1 原身份重投并获 duplicate 确认',
                  pbv1_p4 && pbv1_p4.attempt == 2 && pbv1_p4.outcome == :acked && pbv1_p4.ack_status == 'duplicate')
    checker.check('Phase5 PB@v1 确认后 PB@v2 才投递并应用',
                  pbv2_p4 && pbv2_p4.attempt == 1 && pbv2_p4.outcome == :acked && pbv2_p4.ack_status == 'applied')
    checker.check('Phase5 PB@v1 业务应用仍为 1 次，PB@v2 为 1 次',
                  r4.receiver.apply_call_count('B-BLOCK', 1) == 1 &&
                    r4.receiver.apply_call_count('B-BLOCK', 2) == 1)
    r4.close

    # ------------------------------------------------------------------
    # Phase 6: inner rollback carries no candidate; outer other facts commit.
    # ------------------------------------------------------------------
    banner('Phase 6  内层回滚候选通知；外层其他事实正常提交并发布')
    source.transaction do
      source.transaction(savepoint: true) do
        backfill.call('B-INNER-RB', 1, { repair_count: 1, total_minutes: 10 },
                      'nid-cand-inner', '内层候选：随保存点回滚')
        raise Sequel::Rollback
      end
      outer_digest = backfill.call('B-OUTER-OK', 1, { repair_count: 21, total_minutes: 410 },
                                   'nid-outer-ok-v1', '外层正常提交的其他事实')
    end
    checker.check('Phase6 内层候选事实 B-INNER-RB@1 不存在',
                  source[:repair_facts].where(batch_key: 'B-INNER-RB').count == 0)
    checker.check('Phase6 内层候选通知 nid-cand-inner 未被带出',
                  source[:reliable_notifications].where(notification_id: 'nid-cand-inner').count == 0)
    checker.check('Phase6 外层其他事实 B-OUTER-OK@1 正常提交',
                  source[:repair_facts].where(batch_key: 'B-OUTER-OK', version: 1).count == 1)

    r5 = ReceiverSession.new(log: log, policy: ReliableNotificationHarness::ReceiverPolicy.new([]),
                             mode: options[:transport], read_timeout: 5)
    p5 = source.reliable_notifications_publisher(r5.transport)
    events_p5 = p5.recover!
    outer_event = events_p5.find { |e| e.notification_id == 'nid-outer-ok-v1' }
    checker.check('Phase6 外层合法通知 nid-outer-ok-v1 正常投递应用',
                  outer_event && outer_event.outcome == :acked && outer_event.ack_status == 'applied')
    checker.check('Phase6 外层事实在接收端业务应用',
                  r5.receiver.apply_call_count('B-OUTER-OK', 1) == 1)
    r5.close

    # ------------------------------------------------------------------
    # Reconciliation: three ledgers.
    # ------------------------------------------------------------------
    banner('核账一  落库版本（源库 repair_facts + reliable_notifications）')
    fact_rows = source[:repair_facts].order(:batch_key, :version).all
    outbox_rows = source[:reliable_notifications].order(:id).all
    puts format('%-14s %-7s %-8s %-12s %-40s %s', 'batch', 'ver', 'count', 'digest', 'notification_id', 'status/attempts')
    fact_rows.each do |row|
      ob = source[:reliable_notifications][batch_key: row[:batch_key], version: row[:version]]
      puts format('%-14s %-7d %-8d %-12s %-40s %s/%d',
                  row[:batch_key], row[:version], row[:repair_count], row[:digest][0, 12],
                  ob ? ob[:notification_id] : '<missing>', ob ? ob[:status] : '-', ob ? ob[:attempts] : 0)
    end
    committed_versions = fact_rows.map { |r| [r[:batch_key], r[:version]] }.sort
    expected_versions = [
      ['B1', 1], ['B1', 2], ['B2', 1],
      ['B-BLOCK', 1], ['B-BLOCK', 2], ['B-OTHER', 1],
      ['B-OUTER-OK', 1]
    ].sort
    checker.check('落库 提交事实版本集合与预期完全一致(7 个版本，回滚候选不在其中)',
                  committed_versions == expected_versions,
                  "actual=#{committed_versions.inspect}")
    checker.check('落库 每个提交版本恰有一条 outbox 通知且 (batch,version) 唯一',
                  outbox_rows.length == 7 &&
                    outbox_rows.map { |r| [r[:batch_key], r[:version]] }.uniq.length == 7)
    checker.check('落库 所有 outbox 通知最终 acked',
                  outbox_rows.all? { |r| r[:status] == 'acked' },
                  outbox_rows.map { |r| [r[:notification_id], r[:status]] }.inspect)
    checker.check('落库 B1@v1 与 PB@v1 各经历 2 次投递尝试，其余 1 次',
                  source[:reliable_notifications][notification_id: 'nid-b1-v1'][:attempts] == 2 &&
                    source[:reliable_notifications][notification_id: 'nid-pb-v1'][:attempts] == 2 &&
                    source[:reliable_notifications][notification_id: 'nid-b1-v2'][:attempts] == 1)

    banner('核账二  实际投递（发送端投递日志 + 接收端投递记录表）')
    puts 'Sender delivery sequence (what was actually sent over the channel):'
    log.sends.each do |entry|
      ack_suffix = entry[:ack_status] ? " (ack=#{entry[:ack_status]})" : ''
      puts "  #{'%2d' % entry[:seq]}  #{entry[:notification_id].ljust(16)} " \
           "#{entry[:batch_key].ljust(10)} v#{entry[:version]} attempt=#{entry[:attempt]} " \
           "-> #{entry[:outcome]}#{ack_suffix}"
    end
    expected_send_sequence = [
      ['nid-b1-v1', 1, 1, 'ack_lost'],
      ['nid-b1-v1', 1, 2, 'acked'],
      ['nid-b1-v2', 2, 1, 'acked'],
      ['nid-b2-v1', 1, 1, 'acked'],
      ['nid-pb-v1', 1, 1, 'timeout'],
      ['nid-ob-v1', 1, 1, 'acked'],
      ['nid-pb-v1', 1, 2, 'acked'],
      ['nid-pb-v2', 2, 1, 'acked'],
      ['nid-outer-ok-v1', 1, 1, 'acked']
    ]
    actual_send_sequence = log.sends.map { |e| [e[:notification_id], e[:version], e[:attempt], e[:outcome].to_s] }
    checker.check('投递 发送序列与剧本完全一致(9 次投递，含 v1 重复与跨批穿插)',
                  actual_send_sequence == expected_send_sequence,
                  "actual=#{actual_send_sequence.inspect}")
    dup_acks = log.sends.select { |e| e[:ack_status] == 'duplicate' }.map { |e| e[:notification_id] }
    checker.check('投递 两次 v1 重投均按原身份收到 duplicate 确认',
                  dup_acks == %w[nid-b1-v1 nid-pb-v1], dup_acks.inspect)
    rolled_back_ids = %w[nid-rollback-a-v1 nid-cand-inner]
    checker.check('投递 两次回滚的候选通知从未被投递',
                  log.sends.none? { |e| rolled_back_ids.include?(e[:notification_id]) })

    # Per-batch ordering property from the actual send timeline.
    order_index = lambda do |entries, id, attempt|
      entries.index { |e| e[:notification_id] == id && e[:attempt] == attempt }
    end
    i_b1_v1_first = order_index.call(log.sends, 'nid-b1-v1', 1)
    i_b1_v1_dup = order_index.call(log.sends, 'nid-b1-v1', 2)
    i_b1_v2 = order_index.call(log.sends, 'nid-b1-v2', 1)
    checker.check('投递 B1 批：v1 首次与重投都早于 v2 首次发送',
                  i_b1_v1_first < i_b1_v1_dup && i_b1_v1_dup < i_b1_v2)
    i_pb_v1_first = order_index.call(log.sends, 'nid-pb-v1', 1)
    i_ob_v1 = order_index.call(log.sends, 'nid-ob-v1', 1)
    i_pb_v1_dup = order_index.call(log.sends, 'nid-pb-v1', 2)
    i_pb_v2 = order_index.call(log.sends, 'nid-pb-v2', 1)
    checker.check('投递 PB 批：v1 超时后 OB 批插入，随后 v1 重投确认，最后 v2',
                  i_pb_v1_first < i_ob_v1 && i_ob_v1 < i_pb_v1_dup && i_pb_v1_dup < i_pb_v2)

    # Stable identity/content on resend: the two B1 v1 envelopes differ only
    # in the attempt marker.
    raw_first = log.sends.find { |e| e[:notification_id] == 'nid-b1-v1' && e[:attempt] == 1 }[:raw]
    raw_second = log.sends.find { |e| e[:notification_id] == 'nid-b1-v1' && e[:attempt] == 2 }[:raw]
    env_first = JSON.parse(raw_first)
    env_second = JSON.parse(raw_second)
    checker.check('投递 重送的是原通知：notification_id/batch/version/payload 完全一致',
                  env_first['notification_id'] == env_second['notification_id'] &&
                    env_first['batch_key'] == env_second['batch_key'] &&
                    env_first['version'] == env_second['version'] &&
                    env_first['payload'] == env_second['payload'] &&
                    env_first['protocol'] == env_second['protocol'] &&
                    env_first['attempt'] == 1 && env_second['attempt'] == 2)

    receiver = ReliableNotificationHarness::ScriptedReceiver.new(
      db_path: RECEIVER_DB, policy: ReliableNotificationHarness::ReceiverPolicy.new([]), log: log
    )
    delivery_rows = receiver.delivery_rows
    puts 'Receiver delivery_attempts table:'
    delivery_rows.each do |row|
      puts format('  #%<id>-2d %<nid>-16s %<batch>-10s v%<ver>d attempt=%<att>d received_outcome=%<out>s',
                   id: row[:id], nid: row[:notification_id], batch: row[:batch_key],
                   ver: row[:version], att: row[:attempt], out: row[:outcome])
    end
    checker.check('投递 接收端记录 9 次入站投递（与发送次数一一对应）', delivery_rows.length == 9)
    receiver.close

    banner('核账三  业务应用（接收端聚合库 repair_summary / apply_calls / inbox）')
    receiver = ReliableNotificationHarness::ScriptedReceiver.new(
      db_path: RECEIVER_DB, policy: ReliableNotificationHarness::ReceiverPolicy.new([]), log: log
    )
    summary = receiver.summary_rows
    apply_calls = receiver.db[:business_apply_calls].order(:id).all
    inbox_rows = receiver.db[:reliable_notification_inbox].order(:notification_id).all
    version_rows = receiver.db[:reliable_batch_versions].order(:batch_key, :version).all
    puts format('%-14s %-7s %-16s %-12s %-8s', 'batch', 'ver', 'notification_id', 'digest', 'count')
    summary.each do |row|
      puts format('%-14s %-7d %-16s %-12s %-8d',
                 row[:batch_key], row[:version], row[:notification_id], row[:fact_digest][0, 12],
                 receiver.apply_call_count(row[:batch_key], row[:version]))
    end
    checker.check('应用 聚合结果 repair_summary 恰有 7 个版本行', summary.length == 7, summary.length.to_s)
    checker.check('应用 业务应用块总计被调用 7 次（每版本恰好一次，重复投递未重复应用）',
                  apply_calls.length == 7, apply_calls.length.to_s)
    checker.check('应用 inbox 按原身份记录 7 条', inbox_rows.length == 7)
    checker.check('应用 applied_versions 复合主键记录 7 个 (batch,version)', version_rows.length == 7)

    # Cross-ledger correspondence: source committed fact digest == receiver
    # applied summary digest for every version.
    mismatch = fact_rows.map do |fact|
      applied = summary.find { |r| r[:batch_key] == fact[:batch_key] && r[:version] == fact[:version] }
      [fact[:batch_key], fact[:version], fact[:digest], applied&.fetch(:fact_digest, nil)]
    end.reject { |_, _, source_digest, applied_digest| source_digest == applied_digest }
    checker.check('应用 每份提交事实版本的摘要与源库 digest 一一对应', mismatch.empty?, mismatch.inspect)

    applied_versions = summary.map { |r| [r[:batch_key], r[:version]] }.sort
    checker.check('应用 已应用版本集合 == 落库提交版本集合',
                  applied_versions == expected_versions,
                  "applied=#{applied_versions.inspect}")

    report = {
      sequel_version: Sequel::VERSION,
      sqlite_driver: DRIVER,
      transport: options[:transport].to_s,
      checks_total: checker.instance_variable_get(:@checks),
      failures: checker.instance_variable_get(:@failures),
      committed_versions: committed_versions,
      send_sequence: actual_send_sequence,
      receiver_delivery_outcomes: delivery_rows.map { |r| [r[:notification_id], r[:version], r[:attempt], r[:outcome]] },
      applied_versions: applied_versions,
      outbox_rows: outbox_rows.map { |r| r.values_at(:notification_id, :batch_key, :version, :status, :attempts) }
    }
    File.write(REPORT_JSON, JSON.pretty_generate(report))

    source.disconnect
    receiver.close

    failures = checker.summary
    puts
    if failures.empty?
      puts 'ACCEPTANCE_RESULT: ALL CHECKS PASSED'
      puts "Report written to #{REPORT_JSON}"
      0
    else
      puts 'ACCEPTANCE_RESULT: FAILURES PRESENT'
      puts "Report written to #{REPORT_JSON}"
      1
    end
  rescue StandardError => e
    puts "ACCEPTANCE_ERROR: #{e.class}: #{e.message}"
    puts e.backtrace.first(20).join("\n")
    2
  end
end

exit Acceptance.run if __FILE__ == $PROGRAM_NAME
