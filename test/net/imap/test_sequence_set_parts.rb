# frozen_string_literal: true

require "net/imap"
require "test/unit"

class IMAPSequenceSetPartsTest < Net::IMAP::TestCase
  SequenceSet     = Net::IMAP::SequenceSet
  DataFormatError = Net::IMAP::DataFormatError

  def assert_parts(expected, set, max_bytes)
    parts = SequenceSet.new(set).each_part(max_bytes).to_a
    assert_equal expected, parts.map(&:to_s)
    parts.each do |part|
      assert_operator part.to_s.bytesize, :<=, max_bytes
      assert part.valid?
    end
    assert_equal SequenceSet.new(set), parts.reduce(SequenceSet.new) { |all, p| all.merge(p) }
  end

  test "splits discrete numbers to fit the byte budget" do
    assert_parts ["3:5", "8:9"], [3, 4, 5, 8, 9], 4
    assert_parts ["3", "4", "5", "8", "9"], [3, 4, 5, 8, 9], 2
  end

  test "keeps high priority neighbors together while the budget allows" do
    assert_parts ["3:4", "8"], [3, 4, 8], 3
    assert_parts ["3", "4", "8"], [3, 4, 8], 2
  end

  test "counts digits, colons, and commas against the budget" do
    assert_parts ["1:100"], "1:100", 5
    assert_parts ["1:99", "100"], "1:100", 4
  end

  test "narrows and splits ranges without losing members" do
    assert_parts ["1:99", "100"], "1:100", 4
    assert_parts %w[12345 12346 12347 12348 12349], "12345:12349", 5
  end

  test "supports the star member" do
    assert_parts ["1:*"], [1..], 3
    assert_parts ["*"], :*, 1
    assert_parts ["9", "11:*"], "9,11:*", 4
  end

  test "returns no parts for an empty set" do
    assert_equal [], SequenceSet.new.each_part(4).to_a
  end

  test "returns an enumerator without a block" do
    enum = SequenceSet[3, 4, 8].each_part(2)
    assert_instance_of Enumerator, enum
    assert_equal ["3", "4", "8"], enum.map(&:to_s)
  end

  test "parts returns the same parts as each_part" do
    set = SequenceSet[3, 4, 5, 8, 9]
    assert_equal set.each_part(4).map(&:to_s), set.parts(4).map(&:to_s)
  end

  test "rejects non-positive budgets" do
    assert_raise_with_message(ArgumentError, /max_bytes/) do
      SequenceSet[3].each_part(0).to_a
    end
    assert_raise_with_message(ArgumentError, /max_bytes/) do
      SequenceSet[3].each_part(-1).to_a
    end
  end

  test "raises when a single member cannot fit" do
    assert_raise_with_message(ArgumentError, /max_bytes is too small/) do
      SequenceSet[12345].each_part(3).to_a
    end
  end

  test "does not modify the receiver" do
    set = SequenceSet["1:100"]
    set.each_part(4).to_a
    assert_equal "1:100", set.to_s
  end
end
