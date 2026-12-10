# frozen_string_literal: true

# Self-contained scenario test for MailboxArchiver.  Runs with plain ruby
# (no test-unit / minitest dependency):
#
#   ruby archiver/test/test_mailbox_archiver.rb
#
# It is also picked up by `rake test`.
#
# Scenario covered (see archiver/README.md):
#   * The busy mailbox gets two IDLE notifications for a single new message.
#   * The quiet mailbox receives one message during silence (no notification).
#   * The busy connection drops while the first body is still being archived;
#     after reconnect the server replays the original notification.
#   * Both mailboxes must end the round with exactly one new real message.
#   * Duplicate notifications stay visible in the history but never add
#     downloads; the interrupted body is completed after reconnect; already
#     confirmed messages remain usable and are never re-fetched.
#   * The quiet mailbox is inspected independently within its poll interval
#     even while the busy mailbox is still receiving, and the settlement
#     page records when that inspection actually completed.
#   * The handover page exposes confirmed range, unfinished position and
#     final received count per mailbox; empty windows settle too.

$LOAD_PATH.unshift File.expand_path("../../lib", __dir__)
$LOAD_PATH.unshift File.expand_path("../lib", __dir__)

require "socket"
require "net/imap"
require "mailbox_archiver"

module ArchiverScenarioTest
  class ClientGone < StandardError; end

  # One scripted server end of an IMAP connection.
  class ImapScript
    def initialize(socket, log)
      @socket = socket
      @log = log
    end

    def greet
      write("* OK fake IMAP server ready")
    end

    def write(line)
      @log << line
      @socket.write("#{line}\r\n")
    end

    def write_raw(raw)
      @log << raw.inspect
      @socket.write(raw)
    end

    def untagged(line)
      write("* #{line}")
    end

    def ok(tag, message = "done")
      write("#{tag} OK #{message}")
    end

    def close!
      @socket.close
    rescue IOError
      nil
    end

    # Reads one command line.  CAPABILITY is answered transparently.
    # Returns [tag, command, args].
    def expect_cmd(command = nil)
      loop do
        line = @socket.gets
        unless line
          raise ClientGone, "client disconnected (expected #{command || 'cmd'})"
        end

        @log << line.chomp
        tag, cmd, args = line.chomp.split(" ", 3)
        cmd = cmd&.upcase
        if cmd == "CAPABILITY"
          untagged("CAPABILITY IMAP4rev2 IDLE")
          ok(tag, "capability done")
          next
        end
        if command && cmd != command
          raise "expected #{command}, got: #{line.chomp}"
        end

        return [tag, cmd, args]
      end
    end

    def expect_done
      line = @socket.gets
      raise ClientGone, "client disconnected (expected DONE)" unless line

      @log << line.chomp
      raise "expected DONE, got: #{line.chomp}" unless line.chomp == "DONE"
    end
  end

  module Harness
    module_function

    # Stands in for the 30s default poll interval so the test runs fast.
    POLL_INTERVAL = 0.4

    def run
      checks = 0
      assert = lambda do |condition, message|
        raise "assertion failed: #{message}" unless condition

        checks += 1
        puts "ok #{checks} - #{message}"
      end
      assert_equal = lambda do |expected, actual, message|
        assert.call(expected == actual,
                    "#{message} (expected #{expected.inspect}, " \
                    "got #{actual.inspect})")
      end

      server_errors = []
      server_logs = Hash.new { |hash, key| hash[key] = [] }
      busy_fetches = []
      quiet_fetches = []

      busy_connections = Queue.new
      quiet_connections = Queue.new

      busy_fetch_started = Queue.new
      busy_drop_release = Queue.new

      busy_server = Thread.new do
        run_busy_server(busy_connections, busy_fetches, busy_fetch_started,
                        busy_drop_release, server_logs[:busy], server_errors)
      end
      quiet_server = Thread.new do
        run_quiet_server(quiet_connections, quiet_fetches,
                         server_logs[:quiet], server_errors)
      end

      store = MailboxArchiver::MemoryStore.new("BUSY" => { 1 => "busy-body-1" })
      archiver = MailboxArchiver.new(store: store, reconnect_delay: 0.05)
      archiver.add_mailbox("BUSY", host: "busy.test", port: 0,
                           user: "u", password: "p",
                           poll_interval: POLL_INTERVAL, confirmed: [1],
                           imap_factory: fake_imap_factory(busy_connections))
      archiver.add_mailbox("QUIET", host: "quiet.test", port: 0,
                           user: "u", password: "p",
                           poll_interval: POLL_INTERVAL,
                           imap_factory: fake_imap_factory(quiet_connections))

      begin
        archiver.start

        # The busy mailbox announces one message twice; the archiver fetches
        # it and the server holds the body (message still unconfirmed).
        pop_with_timeout(busy_fetch_started,
                         "busy mailbox to start archiving uid 2")
        t_busy_fetching = Time.now

        # Handover page, mid-round: uid 1 confirmed, uid 2 unfinished.
        mid = archiver.handover["BUSY"]
        assert_equal.call("1", mid.confirmed_range,
                          "mid-round busy confirmed range keeps the " \
                          "previously confirmed message")
        assert_equal.call(2, mid.pending_position,
                          "mid-round busy unfinished position is the " \
                          "in-flight uid 2")

        # The quiet mailbox must inspect independently within its poll
        # interval, while the busy mailbox is still receiving.
        quiet_poll = wait_for("quiet mailbox poll settlement") do
          archiver.settlements["QUIET"]
            .find { |s| s.trigger == :poll && s.new_uids == [1] }
        end
        assert.call(quiet_poll.completed_at.is_a?(Time),
                    "settlement page records when the quiet poll actually " \
                    "completed")
        assert.call(quiet_poll.completed_at >= t_busy_fetching,
                    "quiet poll completed while the busy mailbox was still " \
                    "receiving")
        assert.call(quiet_poll.since_previous <= POLL_INTERVAL + 0.5,
                    "quiet poll started within the poll interval of the " \
                    "last conclusive check")

        # Only now may the busy connection drop.
        busy_drop_release << true
        t_released = Time.now
        assert.call(quiet_poll.completed_at < t_released,
                    "quiet inspection finished before the busy download " \
                    "even ended")

        # After reconnect the interrupted body is completed.
        wait_for("busy mailbox to finish uid 2 after reconnect") do
          archiver.handover["BUSY"].received_count == 1
        end
        wait_for("replayed notification to reach the history") do
          archiver.handover["BUSY"].notifications.size >= 5
        end

        # The quiet mailbox keeps settling plain empty windows.
        wait_for("quiet mailbox empty-window settlement") do
          archiver.settlements["QUIET"].count { |s| s.trigger == :poll } >= 2
        end
      ensure
        # Unblock the busy server if the test failed before releasing it.
        busy_drop_release << true
        archiver.stop
        busy_server.join(5)
        quiet_server.join(5)
      end

      # --- final handover page ---

      busy = archiver.handover["BUSY"]
      quiet = archiver.handover["QUIET"]

      assert_equal.call(1, busy.received_count,
                        "busy mailbox gained exactly one real message")
      assert_equal.call(1, quiet.received_count,
                        "quiet mailbox gained exactly one real message")
      assert_equal.call("1:2", busy.confirmed_range,
                        "busy confirmed range covers both messages")
      assert_equal.call("1", quiet.confirmed_range,
                        "quiet confirmed range covers its message")
      assert_equal.call(nil, busy.pending_position,
                        "busy mailbox has no unfinished position left")
      assert_equal.call(nil, quiet.pending_position,
                        "quiet mailbox has no unfinished position left")

      # --- durability ---

      assert_equal.call({ 1 => "busy-body-1", 2 => "busy-body-2" },
                        store["BUSY"],
                        "interrupted body was completed and the confirmed " \
                        "message stayed usable")
      assert_equal.call({ 1 => "quiet-body-1" }, store["QUIET"],
                        "quiet message body was archived")

      # --- duplicate notifications: in history, no extra downloads ---

      assert_equal.call(5, busy.notifications.size,
                        "busy notification history records every announcement")
      assert_equal.call(3, busy.duplicate_notifications.size,
                        "re-announced notifications are flagged as " \
                        "duplicates in the history")
      assert_equal.call([2, 2], busy_fetches,
                        "duplicate notifications added no downloads (only " \
                        "the dropped fetch and its one-time completion)")
      assert_equal.call([1], quiet_fetches,
                        "quiet mailbox downloaded its message once")

      # --- settlement page ---

      empty_windows = archiver.settlements["QUIET"].select do |s|
        s.trigger == :poll && s.new_uids.empty?
      end
      assert.call(!empty_windows.empty?,
                  "normal empty windows settle explicitly")
      assert.call(empty_windows.all? { |s| s.completed_at.is_a?(Time) },
                  "every settlement records its completion time")

      assert.call(server_errors.empty?,
                  "no scripted server errors: " \
                  "#{server_errors.first(3).join(' | ')}")

      puts
      puts "All #{checks} archiver scenario checks passed."
    end

    def wait_for(description, timeout: 15)
      deadline = Time.now + timeout
      loop do
        result = yield
        return result if result
        raise "timeout waiting for: #{description}" if Time.now > deadline

        sleep 0.02
      end
    end

    def pop_with_timeout(queue, description, timeout: 15)
      deadline = Time.now + timeout
      loop do
        begin
          return queue.pop(true)
        rescue ThreadError
          raise "timeout waiting for: #{description}" if Time.now > deadline

          sleep 0.02
        end
      end
    end

    # Builds an imap_factory whose connections run over UNIX socketpairs, so
    # the whole scenario runs without any real network.  Every client
    # connect pushes the server end of a fresh pair onto +connections+
    # (the fake "accept").
    def fake_imap_factory(connections)
      client_class = Class.new(Net::IMAP) do
        define_method(:tcp_socket) do |_host, _port|
          client_end, server_end = UNIXSocket.pair
          connections << server_end
          client_end
        end
      end
      ->(host:, port:, ssl:) { client_class.new(host, port: port, ssl: false) }
    end

    def run_busy_server(connections, fetches, fetch_started, drop_release,
                        log, errors)
      # --- connection 1: one new message, notified twice, drop mid-archive ---
      io = ImapScript.new(connections.pop, log)
      io.greet
      tag, = io.expect_cmd("LOGIN")
      io.ok(tag, "logged in")
      tag, = io.expect_cmd("SELECT")
      io.untagged("1 EXISTS")
      io.untagged("1 RECENT")
      io.untagged("OK [UIDVALIDITY 99] valid")
      io.ok(tag, "selected")
      tag, = io.expect_cmd("NOOP")
      io.ok(tag)
      tag, = io.expect_cmd("UID") # UID SEARCH
      io.untagged("SEARCH 1")
      io.ok(tag)
      tag, = io.expect_cmd("IDLE")
      io.untagged("2 EXISTS") # one new message ...
      io.untagged("2 EXISTS") # ... announced twice in the same IDLE
      io.expect_done
      io.ok(tag, "idle terminated")
      tag, = io.expect_cmd("NOOP")
      io.ok(tag)
      tag, = io.expect_cmd("UID") # UID SEARCH
      io.untagged("SEARCH 1 2")
      io.ok(tag)
      tag, _cmd, args = io.expect_cmd("UID") # UID FETCH 2 (BODY.PEEK[])
      unless args&.start_with?("FETCH 2 ")
        raise "expected UID FETCH 2, got #{args}"
      end

      fetches << 2
      fetch_started << true
      drop_release.pop # hold the body until the test allows the drop
      io.close!        # connection drops while the body is unconfirmed

      # --- connection 2: replayed notification, body completed ---
      io = ImapScript.new(connections.pop, log)
      io.greet
      tag, = io.expect_cmd("LOGIN")
      io.ok(tag, "logged in")
      tag, = io.expect_cmd("SELECT")
      io.untagged("2 EXISTS")
      io.untagged("OK [UIDVALIDITY 99] valid")
      io.ok(tag, "selected")
      tag, = io.expect_cmd("NOOP")
      io.ok(tag)
      tag, = io.expect_cmd("UID") # UID SEARCH
      io.untagged("SEARCH 1 2")
      io.ok(tag)
      tag, _cmd, args = io.expect_cmd("UID") # UID FETCH 2 (BODY.PEEK[])
      unless args&.start_with?("FETCH 2 ")
        raise "expected UID FETCH 2, got #{args}"
      end

      fetches << 2
      io.write_raw("* 2 FETCH (UID 2 BODY[] {11}\r\nbusy-body-2)\r\n")
      io.ok(tag)
      tag, = io.expect_cmd("IDLE")
      io.untagged("2 EXISTS") # server replays the original notification
      io.expect_done
      io.ok(tag, "idle terminated")
      loop do # steady state: polls and notify-driven reconciles
        tag, cmd, = io.expect_cmd
        case cmd
        when "NOOP" then io.ok(tag)
        when "UID"  then io.untagged("SEARCH 1 2"); io.ok(tag)
        when "IDLE" then io.expect_done; io.ok(tag, "idle terminated")
        else io.ok(tag)
        end
      end
    rescue ClientGone
      # client went away after the test finished
    rescue => error
      errors << "busy server: #{error.class}: #{error.message}"
    end

    def run_quiet_server(connections, fetches, log, errors)
      io = ImapScript.new(connections.pop, log)
      io.greet
      tag, = io.expect_cmd("LOGIN")
      io.ok(tag, "logged in")
      tag, = io.expect_cmd("SELECT")
      io.untagged("0 EXISTS")
      io.untagged("OK [UIDVALIDITY 77] valid")
      io.ok(tag, "selected")
      tag, = io.expect_cmd("NOOP")
      io.ok(tag)
      tag, = io.expect_cmd("UID") # UID SEARCH
      io.untagged("SEARCH") # nothing yet
      io.ok(tag)
      tag, = io.expect_cmd("IDLE")
      io.expect_done # silence: the message arrives without any notification
      io.ok(tag, "idle terminated")
      tag, = io.expect_cmd("NOOP")
      io.ok(tag)
      tag, = io.expect_cmd("UID") # UID SEARCH
      io.untagged("SEARCH 1") # the poll discovers the silently arrived message
      io.ok(tag)
      tag, _cmd, args = io.expect_cmd("UID") # UID FETCH 1 (BODY.PEEK[])
      unless args&.start_with?("FETCH 1 ")
        raise "expected UID FETCH 1, got #{args}"
      end

      fetches << 1
      io.write_raw("* 1 FETCH (UID 1 BODY[] {12}\r\nquiet-body-1)\r\n")
      io.ok(tag)
      loop do # steady state: empty polling windows
        tag, cmd, = io.expect_cmd
        case cmd
        when "NOOP" then io.ok(tag)
        when "UID"  then io.untagged("SEARCH 1"); io.ok(tag)
        when "IDLE" then io.expect_done; io.ok(tag, "idle terminated")
        else io.ok(tag)
        end
      end
    rescue ClientGone
    rescue => error
      errors << "quiet server: #{error.class}: #{error.message}"
    end
  end
end

ArchiverScenarioTest::Harness.run
