# frozen-string-literal: true
#
# The reliable_notifications extension provides transactional outbox
# publishing with per-batch version ordering and idempotent receivers.
#
# It is built for workflows such as: a repair backfill writes fact versions in
# the same database transaction as the notification that tells the
# aggregation job to recompute. Releasing a savepoint is not committing the
# outer transaction, so a notification row is only ever visible to the
# publisher once the enclosing transaction has actually committed: the
# outbox row and the business facts share the transaction.
#
# Guarantees:
#
# * A notification carries a stable +notification_id+ and the
#   +(batch_key, version)+ identity of the committed fact version it describes.
#   Resending after a lost acknowledgement sends the exact same message.
# * The publisher recovers every unacknowledged notification on restart
#   (+Publisher#recover!+), i.e. it is the resumable publishing entry point.
# * For one +batch_key+, versions are delivered in order and a later version
#   is not sent while the earliest unconfirmed version is still waiting for
#   its acknowledgement. A stalled batch never blocks other batches.
# * The receiver applies each +(batch_key, version)+ (and each
#   +notification_id+) at most once and answers duplicate deliveries with
#   +status: "duplicate"+ using the original identity.
#
# Example:
#
#   DB.extension :reliable_notifications
#   DB.create_reliable_notification_tables!
#   outbox = DB.reliable_notifications_outbox
#
#   DB.transaction do
#     DB[:repair_facts].insert(batch_key: "B-1", version: 1, ...)
#     outbox.enqueue(batch_key: "B-1", version: 1, payload: { ... })
#   end
#
#   publisher = DB.reliable_notifications_publisher(
#     Sequel::ReliableNotifications::TcpTransport.new("127.0.0.1", 9000)
#   )
#   publisher.recover!   # call again after a crash/restart to resume

require 'json'
require 'securerandom'

module Sequel
  module ReliableNotifications
    PROTOCOL = 'sequel-reliable-notification/1'.freeze
    DEFAULT_OUTBOX_TABLE = :reliable_notifications
    DEFAULT_INBOX_TABLE = :reliable_notification_inbox
    DEFAULT_VERSION_TABLE = :reliable_batch_versions
    DEFAULT_KIND = 'repair_backfilled'.freeze
    UNACKED_STATUSES = %w[pending in_flight].freeze
    ACKED_STATUS = 'acked'.freeze

    class Error < Sequel::Error
    end

    class DeliveryError < Error
    end

    # The receiver closed the connection / returned EOF without an
    # acknowledgement (acknowledgement lost after the receiver processed).
    class AckMissing < DeliveryError
    end

    # No acknowledgement arrived before the read timeout.
    class AckTimeout < DeliveryError
    end

    # The acknowledgement was malformed or belonged to another message.
    class InvalidAck < DeliveryError
    end

    # The immutable notification message. Instances are serialized to the wire
    # and persisted as outbox rows; redelivery reuses the same identity and
    # payload.
    class Message
      attr_reader :notification_id, :batch_key, :version, :kind, :payload, :created_at

      def initialize(notification_id:, batch_key:, version:, payload:,
                     kind: DEFAULT_KIND, created_at: nil)
        @notification_id = notification_id.to_s
        @batch_key = batch_key.to_s
        @version = version.to_i
        @kind = kind.to_s
        @payload = payload.is_a?(String) ? payload : JSON.generate(payload)
        @created_at = created_at
      end

      def self.from_row(row)
        new(
          notification_id: row[:notification_id],
          batch_key: row[:batch_key],
          version: row[:version],
          kind: row[:kind] || DEFAULT_KIND,
          payload: row[:payload],
          created_at: row[:created_at]
        )
      end

      def self.from_envelope(envelope)
        hash = envelope.is_a?(String) ? JSON.parse(envelope) : envelope
        payload = hash['payload']
        new(
          notification_id: hash['notification_id'],
          batch_key: hash['batch_key'],
          version: hash['version'],
          kind: hash['kind'] || DEFAULT_KIND,
          payload: payload.is_a?(String) ? payload : JSON.generate(payload || {}),
          created_at: hash['created_at']
        )
      end

      def payload_object
        JSON.parse(@payload)
      rescue JSON::ParserError
        { 'raw' => @payload }
      end

      # Wire envelope. +attempt+ is the 1-based delivery attempt for this
      # identity; it does not change the message identity or content.
      def to_envelope(attempt: 1)
        payload_value = begin
          JSON.parse(@payload)
        rescue JSON::ParserError
          @payload
        end
        {
          'protocol' => PROTOCOL,
          'notification_id' => @notification_id,
          'batch_key' => @batch_key,
          'version' => @version,
          'kind' => @kind,
          'payload' => payload_value,
          'attempt' => attempt,
          'created_at' => @created_at.to_s
        }
      end

      def to_json(*args)
        JSON.generate(to_envelope, *args)
      end
    end

    # Transport abstraction. Implementations deliver one envelope and return
    # the decoded acknowledgement hash, or raise a DeliveryError subclass when
    # no valid acknowledgement is obtained.
    class Transport
      def deliver(_message, attempt:)
        raise NotImplementedError, "#{self.class} does not implement #deliver"
      end
    end

    # JSON-lines TCP transport to a local aggregation receiver. One fresh
    # connection per delivery attempt; a missing/timed-out acknowledgement is
    # reported as AckMissing/AckTimeout so the outbox keeps the message
    # unconfirmed and the publisher retries the same identity.
    class TcpTransport < Transport
      def initialize(host, port, connect_timeout: 5, read_timeout: 5, logger: nil)
        @host = host
        @port = port
        @connect_timeout = connect_timeout
        @read_timeout = read_timeout
        @logger = logger
      end

      attr_reader :host, :port

      def deliver(message, attempt:)
        require 'socket'
        socket = nil
        begin
          socket = connect_socket
          socket.timeout = @read_timeout if socket.respond_to?(:timeout=)
          socket.write(JSON.generate(message.to_envelope(attempt: attempt)) + "\n")
          socket.flush
          line = socket.gets
          if line.nil?
            raise AckMissing, "receiver closed the connection without acknowledging #{message.notification_id}"
          end

          ack = JSON.parse(line)
          validate_ack!(ack, message)
          ack
        rescue AckMissing, AckTimeout, InvalidAck
          raise
        rescue Timeout::Error, IO::TimeoutError, Errno::ETIMEDOUT => e
          raise AckTimeout, "acknowledgement timed out for #{message.notification_id}: #{e.class}"
        rescue EOFError, Errno::ECONNRESET, Errno::EPIPE, Errno::ECONNREFUSED, Errno::EHOSTUNREACH => e
          raise AckMissing, "delivery connection lost for #{message.notification_id}: #{e.class}: #{e.message}"
        ensure
          socket.close rescue nil if socket
        end
      end

      # Open the client socket. Separated from #deliver so the wire protocol
      # can be exercised with an injectable IO (e.g. a Socket.pair) in tests.
      def connect_socket
        if @connect_timeout
          with_timeout(@connect_timeout) { TCPSocket.new(@host, @port) }
        else
          TCPSocket.new(@host, @port)
        end
      end

      private

      def with_timeout(seconds, &block)
        require 'timeout'
        Timeout.timeout(seconds, &block)
      rescue Timeout::Error
        raise AckTimeout, "connect timed out after #{seconds}s to #{@host}:#{@port}"
      end

      def validate_ack!(ack, message)
        unless ack.is_a?(Hash) && ack['ok'] == true && ack['notification_id'] == message.notification_id
          raise InvalidAck, "invalid acknowledgement for #{message.notification_id}: #{ack.inspect}"
        end
      end
    end

    # Transactional outbox store. All writes are ordinary rows in the caller's
    # database/transaction, so rollback of the enclosing transaction removes
    # candidate notifications together with the business facts.
    class Outbox
      attr_reader :db, :table

      def initialize(db, table: DEFAULT_OUTBOX_TABLE)
        @db = db
        @table = table.to_sym
      end

      def dataset
        @db[@table]
      end

      # Create the outbox table and its ordering/deduplication indexes.
      def create_table!
        @db.create_table(@table, if_not_exists: true) do
          primary_key :id, type: :Bignum
          String :notification_id, size: 64, null: false, unique: true
          String :batch_key, size: 128, null: false
          Integer :version, null: false
          String :kind, size: 64, null: false, default: DEFAULT_KIND
          String :payload, text: true, null: false
          String :status, size: 16, null: false, default: 'pending'
          Integer :attempts, null: false, default: 0
          String :last_error, text: true
          DateTime :created_at, null: false
          DateTime :updated_at
          DateTime :acked_at

          index [:batch_key, :version], unique: true, name: "rn_#{@table}_batch_version_uidx"
          index [:status, :id], name: "rn_#{@table}_status_id_idx"
        end
        self
      end

      # Insert one notification for a committed-or-to-be-committed fact
      # version. Must be called inside the same transaction as the fact write.
      # Returns the stable notification identity (a UUID by default).
      def enqueue(batch_key:, version:, payload:, kind: DEFAULT_KIND,
                  notification_id: nil, now: Time.now.utc)
        identity = notification_id || SecureRandom.uuid
        dataset.insert(
          notification_id: identity,
          batch_key: batch_key.to_s,
          version: version.to_i,
          kind: kind.to_s,
          payload: payload.is_a?(String) ? payload : JSON.generate(payload),
          status: 'pending',
          attempts: 0,
          created_at: now,
          updated_at: now
        )
        identity
      end

      def [](notification_id)
        dataset.where(notification_id: notification_id).first
      end

      # Earliest unconfirmed row for one batch, i.e. the head of its version
      # queue. Version order then insertion id makes the gate deterministic.
      def earliest_unacked(batch_key)
        dataset.where(batch_key: batch_key).where(status: UNACKED_STATUSES)
               .order(:version, :id).first
      end

      # One head row per batch that still has unconfirmed notifications.
      # Batches are returned oldest-head-first so progress is fair across
      # independent repair batches.
      def batch_heads
        rows = dataset.where(status: UNACKED_STATUSES)
                      .order(:batch_key, :version, :id).all
        heads = {}
        rows.each do |row|
          heads[row[:batch_key]] ||= row
        end
        heads.values.sort_by { |row| row[:id] }
      end

      def mark_dispatch!(notification_id, attempt)
        dataset.where(notification_id: notification_id).update(
          status: 'in_flight',
          attempts: attempt,
          updated_at: Time.now.utc
        )
      end

      def record_failure!(notification_id, error:)
        dataset.where(notification_id: notification_id).update(
          last_error: error ? "#{error.class}: #{error.message}"[0, 2000] : nil,
          updated_at: Time.now.utc
        )
      end

      def record_attempt!(notification_id, attempt:, error: nil)
        mark_dispatch!(notification_id, attempt)
        record_failure!(notification_id, error: error)
      end

      def mark_acked!(notification_id)
        now = Time.now.utc
        dataset.where(notification_id: notification_id).update(
          status: ACKED_STATUS,
          acked_at: now,
          updated_at: now,
          last_error: nil
        )
      end

      def status_counts
        dataset.group(:status).count
      end

      def all_rows
        dataset.order(:id).all
      end
    end

    # One publisher step result event.
    Event = Struct.new(
      :phase, :notification_id, :batch_key, :version, :attempt,
      :outcome, :ack_status, :error, keyword_init: true
    )

    # The resumable publisher / recovery entry point.
    #
    # A publisher is safe to construct and call after a process restart: it
    # scans all rows that never reached +acked+ and redelivers the original
    # messages. Within a batch it stops at the first unconfirmed head, so a
    # later version cannot overtake it; it then continues with the next batch,
    # so an awaiting batch does not block unrelated batches.
    class Publisher
      attr_reader :db, :outbox, :transport, :logger, :on_event

      def initialize(db, transport:, table: DEFAULT_OUTBOX_TABLE, logger: nil, on_event: nil)
        @db = db
        @outbox = Outbox.new(db, table: table)
        @transport = transport
        @logger = logger
        @on_event = on_event
      end

      # Recover and publish every pending/unacknowledged notification that can
      # currently make progress. Returns a Report-like array of events.
      def recover!
        events = []
        @outbox.batch_heads.each do |head|
          process_batch(head[:batch_key], events)
        end
        events
      end

      alias run_once recover!
      alias publish_pending recover!

      # Convenience class-level recovery entry:
      #   Sequel::ReliableNotifications::Publisher.recover(db, transport: t)
      def self.recover(db, transport:, **options)
        new(db, transport: transport, **options).recover!
      end

      private

      def process_batch(batch_key, events)
        loop do
          row = @outbox.earliest_unacked(batch_key)
          break unless row

          message = Message.from_row(row)
          attempt = row[:attempts].to_i + 1
          @outbox.mark_dispatch!(message.notification_id, attempt)
          begin
            ack = @transport.deliver(message, attempt: attempt)
            @outbox.mark_acked!(message.notification_id)
            event = Event.new(
              phase: :delivery,
              notification_id: message.notification_id,
              batch_key: message.batch_key,
              version: message.version,
              attempt: attempt,
              outcome: :acked,
              ack_status: ack['status']
            )
            emit(event, events)
          rescue DeliveryError => e
            @outbox.record_failure!(message.notification_id, error: e)
            event = Event.new(
              phase: :delivery,
              notification_id: message.notification_id,
              batch_key: message.batch_key,
              version: message.version,
              attempt: attempt,
              outcome: :unacked,
              error: "#{e.class}: #{e.message}"
            )
            emit(event, events)
            # The head version is not confirmed: do not send this batch's
            # next version in this recovery pass.
            break
          end
        end
      end

      def emit(event, events)
        events << event
        @logger&.info { "reliable_notification #{event.outcome} #{event.batch_key}@#{event.version} " \
                        "id=#{event.notification_id} attempt=#{event.attempt}" }
        @on_event&.call(event)
      end
    end

    # Receiver acknowledgement receipt.
    Receipt = Struct.new(
      :status, :notification_id, :batch_key, :version, :summary, :reason,
      keyword_init: true
    ) do
      def applied?
        status == :applied
      end

      def duplicate?
        status == :duplicate
      end

      # Wire acknowledgement. +status+ is "applied" for the first application
      # of the identity/version and "duplicate" for a redelivery.
      def to_ack
        {
          'ok' => true,
          'protocol' => PROTOCOL,
          'notification_id' => notification_id,
          'batch_key' => batch_key,
          'version' => version.to_i,
          'status' => status.to_s,
          'reason' => reason&.to_s
        }
      end

      def self.applied(message, summary)
        new(
          status: :applied,
          notification_id: message.notification_id,
          batch_key: message.batch_key,
          version: message.version,
          summary: summary
        )
      end

      def self.duplicate(row, reason:)
        new(
          status: :duplicate,
          notification_id: row[:notification_id],
          batch_key: row[:batch_key],
          version: row[:version],
          reason: reason
        )
      end
    end

    # Idempotent receiver-side inbox. The inbox table dedupes by the original
    # notification identity; the applied-versions table enforces exactly-once
    # application per (batch_key, version). The business aggregation block is
    # only invoked for a genuinely new notification and runs in the same
    # transaction as the dedupe ledger.
    class Inbox
      attr_reader :db, :inbox_table, :version_table

      def initialize(db, inbox_table: DEFAULT_INBOX_TABLE, version_table: DEFAULT_VERSION_TABLE)
        @db = db
        @inbox_table = inbox_table.to_sym
        @version_table = version_table.to_sym
      end

      def inbox
        @db[@inbox_table]
      end

      def applied_versions
        @db[@version_table]
      end

      def create_tables!
        @db.create_table(@inbox_table, if_not_exists: true) do
          String :notification_id, size: 64, primary_key: true
          String :batch_key, size: 128, null: false
          Integer :version, null: false
          String :kind, size: 64
          String :payload, text: true
          String :result_status, size: 16, null: false, default: 'applied'
          DateTime :applied_at, null: false
          index [:batch_key, :version], name: "rn_#{@inbox_table}_batch_version_idx"
        end

        @db.create_table(@version_table, if_not_exists: true) do
          String :batch_key, size: 128, null: false
          Integer :version, null: false
          String :notification_id, size: 64, null: false
          String :summary, text: true
          DateTime :applied_at, null: false
          primary_key [:batch_key, :version]
        end
        self
      end

      # Apply +message+ once. When the notification is new, yields the Message
      # so the caller can perform the aggregation business write inside the
      # same transaction; the block's return value is stored as the summary.
      # Returns a Receipt (applied or duplicate).
      def receive(message)
        message = Message.from_envelope(message) unless message.is_a?(Message)

        @db.transaction do
          if existing = inbox.where(notification_id: message.notification_id).first
            return Receipt.duplicate(existing, reason: :notification_id)
          end

          if version_row = applied_versions.where(batch_key: message.batch_key, version: message.version).first
            identity_row = inbox.where(notification_id: version_row[:notification_id]).first || version_row
            return Receipt.duplicate(identity_row, reason: :version)
          end

          applied_at = Time.now.utc
          summary = block_given? ? yield(message) : nil

          inbox.insert(
            notification_id: message.notification_id,
            batch_key: message.batch_key,
            version: message.version,
            kind: message.kind,
            payload: message.payload,
            result_status: 'applied',
            applied_at: applied_at
          )
          applied_versions.insert(
            batch_key: message.batch_key,
            version: message.version,
            notification_id: message.notification_id,
            summary: summary.to_s,
            applied_at: applied_at
          )

          Receipt.applied(message, summary)
        end
      end

      def applied?(batch_key, version)
        applied_versions.where(batch_key: batch_key, version: version).count > 0
      end
    end

    # Reference threaded JSON-lines TCP receiver. The +policy+ callable receives
    # (message, attempt) and returns :ack (default), :drop (process exits after
    # applying, so no acknowledgement is written), or [:hold, seconds] to delay
    # the acknowledgement and exercise sender timeouts. The scripted timing
    # harness in spec/support builds on the same Inbox and framing.
    class TcpReceiver
      def initialize(inbox, host: '127.0.0.1', port: 0, policy: nil,
                     business_apply: nil, logger: nil)
        require 'socket'
        @inbox = inbox
        @host = host
        @port = port
        @policy = policy
        @business_apply = business_apply
        @logger = logger
        @stopped = false
      end

      attr_reader :port

      def start
        @server = TCPServer.new(@host, @port)
        @port = @server.addr[1]
        @thread = Thread.new { accept_loop }
        self
      end

      def stop
        @stopped = true
        @server&.close rescue nil
        @thread&.join(2) rescue nil
      end

      def accept_loop
        until @stopped
          begin
            connection = @server.accept
          rescue IOError, Errno::EBADF
            break
          end
          Thread.new(connection) { |io| handle_connection(io) }
        end
      end

      # Handle one JSON-lines connection. Separated from socket acceptance so
      # the framing/policy logic can be exercised with an IO-like object.
      def handle_connection(io)
        line = io.gets
        return nil unless line

        envelope = JSON.parse(line)
        message = Message.from_envelope(envelope)
        receipt = @inbox.receive(message) do |received|
          @business_apply&.call(received)
        end

        behavior = @policy ? @policy.call(message, envelope['attempt'].to_i) : :ack
        case behavior
        when :drop
          @logger&.info { "receiver dropping ack for #{message.notification_id} (simulated exit)" }
        when Array
          action, delay = behavior
          sleep(delay.to_f) if action == :hold
          io.write(JSON.generate(receipt.to_ack) + "\n") if action == :hold || action == :ack
        else
          io.write(JSON.generate(receipt.to_ack) + "\n")
        end
        receipt
      rescue StandardError => e
        @logger&.warn { "receiver connection error: #{e.class}: #{e.message}" }
        nil
      ensure
        io.close rescue nil
      end
    end
  end

  class Database
    module ReliableNotificationsMethods
      # Build an Outbox bound to this database (does not create tables).
      def reliable_notifications_outbox(table: Sequel::ReliableNotifications::DEFAULT_OUTBOX_TABLE)
        Sequel::ReliableNotifications::Outbox.new(self, table: table)
      end

      # Build a recovery Publisher bound to this database and transport.
      def reliable_notifications_publisher(transport,
                                           table: Sequel::ReliableNotifications::DEFAULT_OUTBOX_TABLE,
                                           logger: nil, on_event: nil)
        Sequel::ReliableNotifications::Publisher.new(
          self, transport: transport, table: table, logger: logger, on_event: on_event
        )
      end

      # Build an idempotent receiver Inbox bound to this database.
      def reliable_notifications_inbox(inbox_table: Sequel::ReliableNotifications::DEFAULT_INBOX_TABLE,
                                      version_table: Sequel::ReliableNotifications::DEFAULT_VERSION_TABLE)
        Sequel::ReliableNotifications::Inbox.new(
          self, inbox_table: inbox_table, version_table: version_table
        )
      end

      # Create the outbox table (and, when +create_inbox+ is true, the receiver
      # dedupe tables) if they do not exist.
      def create_reliable_notification_tables!(table: Sequel::ReliableNotifications::DEFAULT_OUTBOX_TABLE,
                                               create_inbox: false,
                                               inbox_table: Sequel::ReliableNotifications::DEFAULT_INBOX_TABLE,
                                               version_table: Sequel::ReliableNotifications::DEFAULT_VERSION_TABLE)
        reliable_notifications_outbox(table: table).create_table!
        if create_inbox
          reliable_notifications_inbox(inbox_table: inbox_table, version_table: version_table).create_tables!
        end
        self
      end
    end

    register_extension(:reliable_notifications, ReliableNotificationsMethods)
  end
end
