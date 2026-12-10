# frozen_string_literal: true

require "net/imap"
require "tmpdir"
require "test/unit"

class IMAPUIDCollectorTest < Net::IMAP::TestCase
  UIDCollector = Net::IMAP::UIDCollector

  Message = Struct.new(:uid, :body, :flagged, keyword_init: true)

  def open_collector(budget = 4)
    @dir = Dir.mktmpdir("uid-collector")
    UIDCollector.open(@dir, uid_set_bytes: budget)
  end

  def teardown
    super
    FileUtils.remove_entry(@dir) if @dir && File.directory?(@dir)
  end

  def archive_to_receipt(_collector, mailbox, failures: [])
    lambda do |box, uid, content|
      raise "archive failed for #{uid}" if failures.include?(uid)
      "receipt-#{box}-#{uid}-#{content}"
    end
  end

  test "high priority candidates are requested before normal ones" do
    collector = open_collector(4)
    collector.register("inbox", [
      {uid: 3, priority: :high},
      {uid: 4, priority: :high},
      {uid: 8, priority: :high},
      {uid: 5, priority: :normal, flagged: true},
      {uid: 9, priority: :normal},
    ])

    first = collector.next_request("inbox")
    assert_equal "3:4", first.to_s
    assert_operator first.to_s.bytesize, :<=, 4

    result = collector.receive("inbox", [Message.new(uid: 3, body: "c3")],
                               &archive_to_receipt(collector, "inbox"))
    assert_equal [3], result[:confirmed]
    refute collector.confirmed?("inbox", 4)
    refute collector.confirmed?("inbox", 5)

    second = collector.next_request("inbox")
    assert_equal "4", second.to_s
    collector.receive("inbox", [Message.new(uid: 4, body: "c4")],
                      &archive_to_receipt(collector, "inbox"))

    third = collector.next_request("inbox")
    assert_equal "8", third.to_s
    collector.receive("inbox", [Message.new(uid: 8, body: "c8")],
                      &archive_to_receipt(collector, "inbox"))

    fourth = collector.next_request("inbox")
    assert_equal "5,9", fourth.to_s
    assert collector.settled?("inbox") == false
  end

  test "a normal candidate flag does not confirm collection" do
    collector = open_collector(4)
    collector.register("inbox", [{uid: 5, priority: :normal, flagged: true}])
    request = collector.next_request("inbox")
    assert_equal "5", request.to_s

    result = collector.receive("inbox",
                               [Message.new(uid: 5, body: "c5", flagged: true)],
                               &archive_to_receipt(collector, "inbox", failures: [5]))
    assert_equal [], result[:confirmed]
    assert_equal [5], result[:archive_failures]
    refute collector.confirmed?("inbox", 5)
    refute collector.settled?("inbox")
  end

  test "failed archives keep the content and can be retried without re-fetch" do
    collector = open_collector(4)
    collector.register("inbox", [{uid: 5, priority: :normal}])
    collector.next_request("inbox")
    collector.receive("inbox", [Message.new(uid: 5, body: "payload")],
                      &archive_to_receipt(collector, "inbox", failures: [5]))

    assert_equal [5], collector.held_uids("inbox")
    held = Dir.glob(File.join(@dir, "holding", "**", "*.msg")).first
    assert held, "content must be retained after an archive failure"
    assert_equal "payload", File.binread(held)

    retry_result = collector.retry_archive(
      "inbox", &archive_to_receipt(collector, "inbox"))
    assert_equal [5], retry_result[:confirmed]
    assert collector.confirmed?("inbox", 5)
    assert_empty collector.held_uids("inbox")
    assert_equal "receipt-inbox-5-payload", collector.receipt("inbox", 5)
  end

  test "content that has not arrived is skipped until marked ready" do
    collector = open_collector(4)
    collector.register("inbox", [
      {uid: 3, priority: :high},
      {uid: 4, priority: :high, content_ready: false},
    ])
    assert_equal "3", collector.next_request("inbox").to_s
    collector.receive("inbox", [Message.new(uid: 3, body: "c3")],
                      &archive_to_receipt(collector, "inbox"))
    assert_nil collector.next_request("inbox")
    refute collector.settled?("inbox")

    collector.mark_content_ready("inbox", 4)
    assert_equal "4", collector.next_request("inbox").to_s
  end

  test "a mailbox without candidates settles as usual" do
    collector = open_collector(4)
    collector.register("empty", [])
    assert collector.settled?("empty")
    report = collector.close("empty")
    assert_equal [], report[:confirmed]
    assert report[:closed]
  end

  test "a two byte budget still drains high priority first" do
    collector = open_collector(2)
    collector.register("tight", [
      {uid: 3, priority: :high},
      {uid: 4, priority: :high},
      {uid: 8, priority: :high},
      {uid: 5, priority: :normal},
    ])
    requests = [3, 4, 8].map do |uid|
      request = collector.next_request("tight")
      assert_operator request.to_s.bytesize, :<=, 2
      collector.receive("tight", [Message.new(uid: uid, body: "c#{uid}")],
                        &archive_to_receipt(collector, "tight"))
      request.to_s
    end
    assert_equal ["3", "4", "8"], requests
    assert_equal "5", collector.next_request("tight").to_s
  end

  test "restart only retries unconfirmed mail and keeps receipts" do
    collector = open_collector(4)
    collector.register("inbox", [
      {uid: 3, priority: :high},
      {uid: 4, priority: :high},
      {uid: 8, priority: :high},
    ])
    assert_equal "3:4", collector.next_request("inbox").to_s
    collector.receive("inbox", [Message.new(uid: 3, body: "c3")],
                      &archive_to_receipt(collector, "inbox"))

    restarted = UIDCollector.open(@dir, uid_set_bytes: 4)
    assert restarted.confirmed?("inbox", 3)
    assert_equal "receipt-inbox-3-c3", restarted.receipt("inbox", 3)
    assert_equal [4], restarted.requested_uids("inbox")

    assert_equal "4", restarted.next_request("inbox").to_s
    restarted.receive("inbox", [Message.new(uid: 4, body: "c4")],
                      &archive_to_receipt(restarted, "inbox"))
    assert_equal "8", restarted.next_request("inbox").to_s
  end

  test "held content survives restart and a later archive retry" do
    collector = open_collector(4)
    collector.register("inbox", [{uid: 9, priority: :normal}])
    collector.next_request("inbox")
    collector.receive("inbox", [Message.new(uid: 9, body: "kept")],
                      &archive_to_receipt(collector, "inbox", failures: [9]))

    restarted = UIDCollector.open(@dir, uid_set_bytes: 4)
    assert_equal [9], restarted.held_uids("inbox")
    result = restarted.retry_archive("inbox",
                                     &archive_to_receipt(restarted, "inbox"))
    assert_equal [9], result[:confirmed]
    assert_equal "receipt-inbox-9-kept", restarted.receipt("inbox", 9)
    assert restarted.settled?("inbox")
  end

  test "failed archives are not re-fetched while other work remains" do
    collector = open_collector(4)
    collector.register("inbox", [
      {uid: 5, priority: :normal},
      {uid: 9, priority: :normal},
    ])
    first = collector.next_request("inbox")
    assert_equal "5,9", first.to_s
    collector.receive("inbox", [Message.new(uid: 5, body: "c5")],
                      &archive_to_receipt(collector, "inbox", failures: [5]))
    assert_equal [5], collector.held_uids("inbox")

    second = collector.next_request("inbox")
    assert_equal "9", second.to_s
    collector.receive("inbox", [Message.new(uid: 9, body: "c9")],
                      &archive_to_receipt(collector, "inbox"))
    assert_nil collector.next_request("inbox")
    refute collector.settled?("inbox")

    result = collector.retry_archive("inbox",
                                     &archive_to_receipt(collector, "inbox"))
    assert_equal [5], result[:confirmed]
    assert collector.settled?("inbox")
  end

  test "missing responses keep the uids requested for another round" do
    collector = open_collector(4)
    collector.register("inbox", [
      {uid: 3, priority: :high},
      {uid: 4, priority: :high},
    ])
    assert_equal "3:4", collector.next_request("inbox").to_s
    result = collector.receive("inbox", [Message.new(uid: 3, body: "c3")],
                               &archive_to_receipt(collector, "inbox"))
    assert_equal [4], result[:missing]
    assert_equal [4], collector.requested_uids("inbox")
    assert_equal "4", collector.next_request("inbox").to_s
  end
end
