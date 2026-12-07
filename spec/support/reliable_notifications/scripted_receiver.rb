# frozen-string-literal: true
#
# Test/acceptance harness for the reliable_notifications extension.
#
# Provides:
#   * DeliveryLog        - ordered transport-level send/receive evidence
#   * ReceiverPolicy     - scripted acknowledgement timing per notification
#   * ScriptedReceiver   - a real Sequel-backed local aggregation receiver with
#                          durable idempotent application ledgers and a
#                          scriptable ack behaviour (:ack / :drop / :hold)
#   * InProcessTransport - a Transport that serializes the same JSON envelope
#                          as TcpTransport and invokes the receiver directly,
#                          with the same ack-loss/timeout semantics. This lets
#                          the full scenario run where loopback sockets are
#                          unavailable (e.g. a locked-down agent sandbox).
#
# The TCP path uses the identical ScriptedReceiver through
# Sequel::ReliableNotifications::TcpReceiver (see the acceptance script's
# --transport=tcp mode).

require 'json'
require 'timeout'

module ReliableNotificationHarness
  module_function

  def workspace_root
    File.expand_path('../../..', __dir__)
  end

  # Ordered record of every actual delivery attempt, on both the sender and
  # receiver sides.
  class DeliveryLog
    attr_reader :sends, :receives

    def initialize
      @sends = []
      @receives = []
      @mutex = Mutex.new
    end

    def record_send(message, attempt:, raw:, outcome:, ack_status: nil, error: nil)
      @mutex.synchronize do
        @sends << {
          seq: @sends.length + 1,
          side: 'sender',
          notification_id: message.notification_id,
          batch_key: message.batch_key,
          version: message.version,
          attempt: attempt,
          kind: message.kind,
          raw: raw,
          outcome: outcome,
          ack_status: ack_status,
          error: error
        }
      end
    end

    def record_receive(envelope, attempt:, outcome:)
      @mutex.synchronize do
        @receives << {
          seq: @receives.length + 1,
          side: 'receiver',
          notification_id: envelope['notification_id'],
          batch_key: envelope['batch_key'],
          version: envelope['version'],
          attempt: attempt,
          protocol: envelope['protocol'],
          outcome: outcome
        }
      end
    end

    def send_sequence
      @sends.map { |e| [e[:notification_id], e[:version], e[:attempt], e[:outcome]] }
    end

    def receive_sequence
      @receives.map { |e| [e[:notification_id], e[:version], e[:attempt], e[:outcome]] }
    end
  end

  # Scripts receiver acknowledgement timing. Rules are matched in order against
  # the notification identity and delivery attempt. A rule is
  #   [notification_id, behavior]
  #   [notification_id, attempt, behavior]
  # where behavior is :ack, :drop (apply then vanish without an ack), or
  # [:hold, seconds] (delay the ack past the sender read timeout).
  class ReceiverPolicy
    DEFAULT_BEHAVIOR = :ack

    def initialize(rules = [], default: DEFAULT_BEHAVIOR)
      @rules = rules
      @default = default
    end

    def behavior_for(message, attempt)
      @rules.each do |rule|
        identity, rule_attempt, behavior = parse_rule(rule)
        next unless identity == message.notification_id
        next if rule_attempt && rule_attempt != attempt
        return behavior
      end
      @default
    end

    private

    def parse_rule(rule)
      case rule.length
      when 2
        [rule[0], nil, rule[1]]
      when 3
        [rule[0], rule[1], rule[2]]
      else
        raise ArgumentError, "bad policy rule: #{rule.inspect}"
      end
    end
  end

  # The local aggregation job receiver. It persists everything in a real
  # SQLite database (via the same driver bootstrap as the source database),
  # so a receiver "restart" keeps the applied-version facts and can answer a
  # redelivery with the original identity's duplicate receipt.
  class ScriptedReceiver
    BUSINESS_TABLE = :repair_summary
    APPLY_CALLS_TABLE = :business_apply_calls
    DELIVERY_TABLE = :delivery_attempts

    attr_reader :db, :inbox, :log, :policy, :apply_calls

    def initialize(db_path:, policy: nil, log: nil, logger: nil)
      require_relative 'sqlite_shim_bootstrap'
      ReliableNotificationSqliteBootstrap.load!
      require 'sequel' unless defined?(Sequel::Database)
      require_relative '../../../lib/sequel/extensions/reliable_notifications' unless Sequel::Database::EXTENSIONS.key?(:reliable_notifications)

      @db = Sequel.connect("sqlite://#{File.expand_path(db_path)}")
      @db.extension :reliable_notifications
      @inbox = @db.reliable_notifications_inbox
      @inbox.create_tables!
      @policy = policy || ReceiverPolicy.new
      @log = log || DeliveryLog.new
      @logger = logger
      @apply_calls = Hash.new(0)

      create_business_tables!
    end

    def create_business_tables!
      @db.create_table(BUSINESS_TABLE, if_not_exists: true) do
        String :batch_key, size: 128, null: false
        Integer :version, null: false
        String :notification_id, size: 64, null: false
        Integer :repair_count
        Integer :total_minutes
        String :fact_digest, size: 128
        String :summary_payload, text: true
        DateTime :applied_at, null: false
        primary_key [:batch_key, :version]
      end

      @db.create_table(APPLY_CALLS_TABLE, if_not_exists: true) do
        primary_key :id, type: :Bignum
        String :notification_id, size: 64, null: false
        String :batch_key, size: 128, null: false
        Integer :version, null: false
        DateTime :called_at, null: false
      end

      @db.create_table(DELIVERY_TABLE, if_not_exists: true) do
        primary_key :id, type: :Bignum
        String :notification_id, size: 64, null: false
        String :batch_key, size: 128, null: false
        Integer :version, null: false
        Integer :attempt, null: false
        String :outcome, size: 16, null: false
        DateTime :received_at, null: false
      end
    end

    # Handle one envelope (Hash or JSON String) with the scripted timing.
    # Returns the ack Hash, or raises AckMissing/AckTimeout to model a lost
    # acknowledgement.
    def handle_envelope(envelope, attempt: 1)
      message = Sequel::ReliableNotifications::Message.from_envelope(envelope)
      receipt = @inbox.receive(message) { |received| apply_business(received) }
      outcome = receipt.status.to_s
      @log.record_receive(message.to_envelope(attempt: attempt), attempt: attempt, outcome: outcome)
      record_delivery_row!(message, attempt, outcome)

      behavior = @policy.behavior_for(message, attempt)
      case behavior
      when :ack
        ack = receipt.to_ack
        @logger&.info { "receiver ack #{message.notification_id} status=#{outcome}" }
        ack
      when :drop
        # The aggregation job has processed and durably applied the message,
        # but exits before/during sending the acknowledgement.
        @logger&.info { "receiver applied #{message.notification_id} then exited; ack lost" }
        raise Sequel::ReliableNotifications::AckMissing,
              "receiver exited after applying #{message.notification_id}; acknowledgement never sent"
      when Array
        action, delay = behavior
        if action == :hold
          @logger&.info { "receiver holding ack for #{message.notification_id} for #{delay}s" }
          sleep(delay.to_f)
          receipt.to_ack
        else
          receipt.to_ack
        end
      else
        raise ArgumentError, "unknown receiver behavior #{behavior.inspect}"
      end
    end

    # Business effect of the aggregation job: store the version summary and
    # count the actual application invocation (must happen once per version).
    def apply_business(message)
      payload = message.payload_object
      fact = payload['fact'] || payload
      now = Time.now.utc
      @apply_calls[message.notification_id] += 1

      @db[APPLY_CALLS_TABLE].insert(
        notification_id: message.notification_id,
        batch_key: message.batch_key,
        version: message.version,
        called_at: now
      )

      @db[BUSINESS_TABLE].insert(
        batch_key: message.batch_key,
        version: message.version,
        notification_id: message.notification_id,
        repair_count: fact['repair_count'],
        total_minutes: fact['total_minutes'],
        fact_digest: fact['digest'],
        summary_payload: message.payload,
        applied_at: now
      )
      { repair_count: fact['repair_count'], total_minutes: fact['total_minutes'] }.to_json
    end

    def summary_rows
      @db[BUSINESS_TABLE].order(:batch_key, :version).all
    end

    def apply_call_count(batch_key, version)
      @db[APPLY_CALLS_TABLE].where(batch_key: batch_key, version: version).count
    end

    def delivery_rows
      @db[DELIVERY_TABLE].order(:id).all
    end

    def close
      @db.disconnect
    end

    private

    def record_delivery_row!(message, attempt, outcome)
      @db[DELIVERY_TABLE].insert(
        notification_id: message.notification_id,
        batch_key: message.batch_key,
        version: message.version,
        attempt: attempt,
        outcome: outcome,
        received_at: Time.now.utc
      )
    end
  end

  # In-process transport with wire-identical JSON framing and real ack
  # failure semantics. Used for deterministic verification inside sandboxes
  # where binding loopback sockets is denied.
  class InProcessTransport < Sequel::ReliableNotifications::Transport
    def initialize(receiver, log:, read_timeout: 0.25)
      @receiver = receiver
      @log = log
      @read_timeout = read_timeout
    end

    def deliver(message, attempt:)
      envelope = message.to_envelope(attempt: attempt)
      raw = JSON.generate(envelope)
      begin
        ack = if @read_timeout
                Timeout.timeout(@read_timeout) do
                  @receiver.handle_envelope(envelope, attempt: attempt)
                end
              else
                @receiver.handle_envelope(envelope, attempt: attempt)
              end
      rescue Timeout::Error
        error = Sequel::ReliableNotifications::AckTimeout.new(
          "no acknowledgement within #{@read_timeout}s for #{message.notification_id} (attempt #{attempt})"
        )
        @log.record_send(message, attempt: attempt, raw: raw, outcome: :timeout, error: error.message)
        raise error
      rescue Sequel::ReliableNotifications::DeliveryError => e
        outcome = e.is_a?(Sequel::ReliableNotifications::AckMissing) ? :ack_lost : :delivery_error
        @log.record_send(message, attempt: attempt, raw: raw, outcome: outcome, error: e.message)
        raise
      else
        @log.record_send(
          message, attempt: attempt, raw: raw, outcome: :acked,
          ack_status: ack['status']
        )
        ack
      end
    end
  end

  # Real loopback TCP transport pair used by the acceptance --transport=tcp
  # mode. The sender is Sequel::ReliableNotifications::TcpTransport; this
  # builds the scripted threaded receiver on the same ScriptedReceiver.
  class TcpScriptedReceiver
    def initialize(scripted_receiver, host: '127.0.0.1', port: 0)
      require 'socket'
      @scripted = scripted_receiver
      @server = TCPServer.new(host, port)
      @port = @server.addr[1]
      @stopped = false
      @thread = Thread.new { accept_loop }
    end

    attr_reader :port

    def accept_loop
      until @stopped
        connection = begin
          @server.accept
        rescue IOError, Errno::EBADF
          break
        end
        Thread.new(connection) do |io|
          begin
            line = io.gets
            next unless line
            envelope = JSON.parse(line)
            attempt = envelope['attempt'].to_i
            ack = @scripted.handle_envelope(envelope, attempt: attempt)
            io.write(JSON.generate(ack) + "\n")
          rescue Sequel::ReliableNotifications::AckMissing
            # Scripted receiver simulated an exit after apply: close without ack.
          rescue StandardError => e
            warn "tcp receiver connection error: #{e.class}: #{e.message}"
          ensure
            io.close rescue nil
          end
        end
      end
    end

    def stop
      @stopped = true
      @server.close rescue nil
      @thread.join(2) rescue nil
    end
  end

  # Probe whether real loopback TCP can be bound in the current process.
  def self.tcp_available?
    require 'socket'
    server = TCPServer.new('127.0.0.1', 0)
    server.close
    true
  rescue StandardError
    false
  end
end
