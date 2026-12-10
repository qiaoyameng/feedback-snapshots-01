# frozen_string_literal: true

require "net/imap"

# MailboxArchiver is a notification-driven, multi-mailbox IMAP archiver.
#
# Each mailbox is served by its own worker thread with its own IMAP
# connection, so a busy mailbox can never delay the independent polling
# ("inspection") of a quiet one.  Workers IDLE for server notifications and
# only fetch when something is announced; every mailbox is additionally
# reconciled by a conclusive poll at least every +poll_interval+ seconds
# (30 by default) after its last conclusive check.
#
# Durability model:
# * A message is "confirmed" only after its body has been handed to the
#   store and the store returned (durable confirm).
# * Messages that were discovered but not yet confirmed stay in the
#   "pending" set.  If the connection drops before confirmation, they are
#   re-fetched and completed after reconnect.
# * Notifications are deduplicated by UID knowledge: a notification that
#   only re-announces already known messages is recorded in the history
#   (flagged as a duplicate) but never triggers another download.
#
# Reporting:
# * #handover  - per-mailbox confirmed range, pending (unfinished)
#                position, final received count and notification history.
# * #settlements - per-mailbox list of Settlement entries, one per
#                  conclusive check, including empty ("idle window") polls,
#                  each with its completion time.
class MailboxArchiver
  # Maximum gap between two conclusive checks of the same mailbox.
  DEFAULT_POLL_INTERVAL = 30

  DEFAULT_RECONNECT_DELAY = 1

  # One announced EXISTS event.  +source+ is +:idle+ (notification while
  # idling) or +:command+ (e.g. the SELECT greeting).  A notification is a
  # +duplicate+ when it announces nothing beyond the highest message count
  # already seen for this mailbox.
  Notification = Struct.new(:exists, :source, :recorded_at, :duplicate) do
    def duplicate?
      duplicate
    end
  end

  # One conclusive check ("inspection") of a mailbox.  +trigger+ is
  # +:reconnect+, +:notify+ or +:poll+.  +new_uids+ lists the UIDs that
  # became confirmed during this check (empty for a plain idle window).
  # +since_previous+ is the number of seconds since the previous conclusive
  # check of the same mailbox (+nil+ for the first one).
  Settlement = Struct.new(:trigger, :started_at, :completed_at, :new_uids,
                          :since_previous) do
    def new_count
      new_uids.size
    end
  end

  # Per-mailbox snapshot for the handover page.
  MailboxReport = Struct.new(:mailbox, :confirmed_uids, :pending_uids,
                             :received_uids, :notifications, :settlements,
                             keyword_init: true) do
    # Confirmed UID range, e.g. "1:2" (empty string when nothing confirmed).
    def confirmed_range
      return "" if confirmed_uids.empty?

      Net::IMAP::SequenceSet[*confirmed_uids].to_s
    end

    # Lowest unfinished (discovered but unconfirmed) UID, or nil.
    def pending_position
      pending_uids.min
    end

    # Number of messages newly confirmed during this run.
    def received_count
      received_uids.size
    end

    def duplicate_notifications
      notifications.select(&:duplicate?)
    end
  end

  # Simple in-memory durable store.  Keys off (mailbox, uid) so storing the
  # same message twice is idempotent.  A real deployment would replace this
  # with a transactional store; the archiver only relies on #store returning
  # after the message is durably persisted.
  class MemoryStore
    def initialize(seed = {})
      @data = seed.transform_values(&:dup)
      @mutex = Mutex.new
    end

    def store(mailbox, uid, body)
      @mutex.synchronize { (@data[mailbox] ||= {})[uid] = body }
      nil
    end

    def [](mailbox)
      @mutex.synchronize { (@data[mailbox] ||= {}).dup }
    end

    def uids(mailbox)
      self[mailbox].keys.sort
    end
  end

  def initialize(store: MemoryStore.new,
                 reconnect_delay: DEFAULT_RECONNECT_DELAY)
    @store = store
    @reconnect_delay = reconnect_delay
    @workers = []
    @stopping = false
  end

  def add_mailbox(name, host:, port:, user:, password:,
                  ssl: false,
                  poll_interval: DEFAULT_POLL_INTERVAL,
                  confirmed: [],
                  imap_factory: nil)
    @workers << MailboxWorker.new(
      name, host: host, port: port, user: user, password: password,
      ssl: ssl, poll_interval: poll_interval, confirmed: confirmed,
      store: @store, reconnect_delay: @reconnect_delay,
      imap_factory: imap_factory,
      stopping: -> { @stopping }
    )
    self
  end

  def start
    @workers.each(&:start)
    self
  end

  def stop
    @stopping = true
    @workers.each(&:wakeup)
    @workers.each(&:join)
    self
  end

  # Handover page: { mailbox_name => MailboxReport }
  def handover
    @workers.to_h { |worker| [worker.name, worker.report] }
  end

  # Settlement page: { mailbox_name => [Settlement, ...] }
  def settlements
    @workers.to_h { |worker| [worker.name, worker.settlements] }
  end

  # One worker thread + one IMAP connection per mailbox.
  class MailboxWorker
    attr_reader :name

    def initialize(name, host:, port:, user:, password:, ssl:,
                   poll_interval:, confirmed:, store:, reconnect_delay:,
                   imap_factory:, stopping:)
      @name = name
      @host = host
      @port = port
      @user = user
      @password = password
      @ssl = ssl
      @poll_interval = poll_interval
      @store = store
      @reconnect_delay = reconnect_delay
      @imap_factory = imap_factory ||
        ->(host:, port:, ssl:) { Net::IMAP.new(host, port: port, ssl: ssl) }
      @stopping = stopping

      @mutex = Mutex.new
      @confirmed = confirmed.sort
      @pending = []
      @received = []
      @notifications = []
      @settlements = []
      @max_exists = nil
      @idling = false
      @last_conclusive_mono = nil
      @imap = nil
    end

    def start
      @thread = Thread.new { run_loop }
      self
    end

    def wakeup
      @imap&.idle_done
    rescue Net::IMAP::Error, IOError
      nil
    end

    def join
      thread = @thread
      return unless thread

      thread.join(10) || thread.kill
    end

    def report
      @mutex.synchronize do
        MailboxReport.new(
          mailbox: @name,
          confirmed_uids: @confirmed.dup,
          pending_uids: @pending.dup,
          received_uids: @received.dup,
          notifications: @notifications.dup,
          settlements: @settlements.dup
        )
      end
    end

    def settlements
      report.settlements
    end

    private

    def stopped?
      @stopping.call
    end

    def mono
      Process.clock_gettime(Process::CLOCK_MONOTONIC)
    end

    def run_loop
      until stopped?
        begin
          connect
          reconcile(:reconnect)
          poll_loop
        rescue Net::IMAP::Error, IOError, SystemCallError
          sleep(@reconnect_delay) unless stopped?
        ensure
          safe_disconnect
        end
      end
    end

    def poll_loop
      until stopped?
        remaining = @mutex.synchronize { @last_conclusive_mono } +
                    @poll_interval - mono
        if remaining <= 0
          reconcile(:poll)
        else
          trigger = idle_once(remaining)
          reconcile(trigger)
        end
      end
    end

    def connect
      safe_disconnect
      @imap = @imap_factory.call(host: @host, port: @port, ssl: @ssl)
      @imap.add_response_handler { |resp| record_exists(resp) }
      @imap.login(@user, @password)
      @imap.select(@name)
    end

    def safe_disconnect
      @imap&.disconnect
    rescue Net::IMAP::Error, IOError, SystemCallError
      nil
    end

    def record_exists(resp)
      return unless resp.is_a?(Net::IMAP::UntaggedResponse)
      return unless resp.name == "EXISTS"

      @mutex.synchronize do
        exists = resp.data
        duplicate = !@max_exists.nil? && exists <= @max_exists
        @max_exists = exists if @max_exists.nil? || exists > @max_exists
        source = @idling ? :idle : :command
        @notifications << Notification.new(exists, source, Time.now, duplicate)
      end
    end

    # Idles for at most +timeout+ seconds.  Returns :notify when a message
    # notification woke the idle up, :poll when it simply timed out.
    def idle_once(timeout)
      notified = false
      @mutex.synchronize { @idling = true }
      begin
        @imap.idle(timeout) do |resp|
          if resp.is_a?(Net::IMAP::UntaggedResponse) && resp.name == "EXISTS"
            notified = true
            @imap.idle_done
          end
        end
      ensure
        @mutex.synchronize { @idling = false }
      end
      notified ? :notify : :poll
    end

    # A conclusive check: discover new UIDs, complete pending downloads and
    # record a settlement.  Duplicate or replayed notifications never add
    # downloads because only unknown UIDs are fetched.
    def reconcile(trigger)
      started_mono = mono
      started_at = Time.now
      @imap.noop
      server_uids = @imap.uid_search("UNDELETED")
      @mutex.synchronize do
        @pending |= (server_uids - @confirmed)
        @pending.sort!
      end
      newly_confirmed = []
      while (uid = @mutex.synchronize { @pending.first })
        body = fetch_body(uid)
        @store.store(@name, uid, body) # durable confirm
        @mutex.synchronize do
          @pending.delete(uid)
          @confirmed << uid unless @confirmed.include?(uid)
          @received << uid unless @received.include?(uid)
          newly_confirmed << uid
        end
      end
      finished_mono = mono
      @mutex.synchronize do
        since = @last_conclusive_mono && (started_mono - @last_conclusive_mono)
        @settlements << Settlement.new(trigger, started_at, Time.now,
                                       newly_confirmed, since)
        @last_conclusive_mono = finished_mono
      end
    end

    def fetch_body(uid)
      data = @imap.uid_fetch(uid, "BODY.PEEK[]")
      body = data&.first&.attr&.[]("BODY[]")
      raise Net::IMAP::Error, "no body returned for UID #{uid}" unless body

      body
    end
  end
end
