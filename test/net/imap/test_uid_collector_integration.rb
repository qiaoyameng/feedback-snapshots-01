# frozen_string_literal: true

require "net/imap"
require "tmpdir"
require "test/unit"

class IMAPUIDCollectorWireTest < Net::IMAP::TestCase
  # Captures exactly what Net::IMAP would write for a SequenceSet argument.
  # SequenceSet#send_data is the wire hook used by UID FETCH command encoding.
  class WireCapture
    attr_reader :segments

    def initialize = @segments = []
    private def put_string(segment) = @segments << segment
  end

  UIDCollector   = Net::IMAP::UIDCollector
  FetchedContent = Struct.new(:uid, :content, keyword_init: true)

  def setup
    super
    @dir = Dir.mktmpdir("uid-collector-wire")
  end

  def teardown
    super
    FileUtils.remove_entry(@dir) if File.directory?(@dir)
  end

  # Emits the request on the wire capture and returns the exact UID set
  # segment the server would receive.
  def emit(collector, mailbox, wire)
    request = collector.next_request(mailbox)
    return nil if request.nil?
    request.send_data(wire, nil)
    wire.segments.last
  end

  def respond(collector, mailbox, segment, contents, only: nil)
    uids = Net::IMAP::SequenceSet.new(segment).numbers
    messages = uids
      .select { only.nil? || only.include?(_1) }
      .map { FetchedContent.new(uid: _1, content: contents.fetch(_1, "content-#{_1}")) }
    collector.receive(mailbox, messages) do |box, uid, content|
      assert_equal content, contents[uid]
      "receipt-#{box}-#{uid}"
    end
  end

  test "budget 4: the wire shows 3:4 first, then retries and the remaining UIDs" do
    contents = {3 => "c3", 4 => "c4", 5 => "c5", 8 => "c8", 9 => "c9"}
    collector = UIDCollector.open(@dir, uid_set_bytes: 4)
    collector.register("inbox", [
      {uid: 3, priority: :high},
      {uid: 4, priority: :high},
      {uid: 8, priority: :high},
      {uid: 5, priority: :normal, flagged: true},
      {uid: 9, priority: :normal},
    ])
    wire = WireCapture.new

    first = emit(collector, "inbox", wire)
    assert_equal "3:4", first
    result = respond(collector, "inbox", first, contents, only: [3])
    assert_equal [3], result[:confirmed]
    assert_equal [4], result[:missing]

    second = emit(collector, "inbox", wire)
    assert_equal "4", second
    respond(collector, "inbox", second, contents)

    third = emit(collector, "inbox", wire)
    assert_equal "8", third
    respond(collector, "inbox", third, contents)

    fourth = emit(collector, "inbox", wire)
    assert_equal "5,9", fourth
    respond(collector, "inbox", fourth, contents)

    assert_nil emit(collector, "inbox", wire)
    assert collector.settled?("inbox")
    assert_equal ["3:4", "4", "8", "5,9"], wire.segments
    wire.segments.each { assert_operator _1.bytesize, :<=, 4 }
    [3, 4, 5, 8, 9].each do |uid|
      assert_equal "receipt-inbox-#{uid}", collector.receipt("inbox", uid)
    end
  end

  test "budget 2: wire segments prove high priority UIDs stay ahead" do
    contents = {3 => "c3", 4 => "c4", 5 => "c5", 8 => "c8"}
    collector = UIDCollector.open(File.join(@dir, "tight"), uid_set_bytes: 2)
    collector.register("tight", [
      {uid: 3, priority: :high},
      {uid: 4, priority: :high},
      {uid: 8, priority: :high},
      {uid: 5, priority: :normal},
    ])
    wire = WireCapture.new

    high = Array.new(3) do
      segment = emit(collector, "tight", wire)
      respond(collector, "tight", segment, contents)
      segment
    end
    assert_equal ["3", "4", "8"], high
    assert high.all? { _1.bytesize <= 2 }

    normal = emit(collector, "tight", wire)
    assert_equal "5", normal
    respond(collector, "tight", normal, contents)
    assert_nil emit(collector, "tight", wire)
    assert collector.settled?("tight")
    assert_equal ["3", "4", "8", "5"], wire.segments
  end

  test "no-candidate mailbox settles without emitting a segment" do
    collector = UIDCollector.open(File.join(@dir, "empty"), uid_set_bytes: 4)
    collector.register("empty", [])
    wire = WireCapture.new
    assert_nil emit(collector, "empty", wire)
    assert collector.settled?("empty")
    report = collector.close("empty")
    assert_equal [], report[:confirmed]
    assert report[:closed]
    assert_empty wire.segments
  end
end
