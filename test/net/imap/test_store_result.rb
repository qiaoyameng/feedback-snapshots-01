# frozen_string_literal: true

require "net/imap"
require "test/unit"

class StoreResultTest < Net::IMAP::TestCase
  StoreResult     = Net::IMAP::StoreResult
  SequenceSet     = Net::IMAP::SequenceSet
  DataFormatError = Net::IMAP::DataFormatError

  test ".new defaults to an empty modified set" do
    result = StoreResult.new([:a, :b])
    assert_equal SequenceSet.empty, result.modified
    refute result.rejected?
    assert result.complete?
  end

  test ".new converts modified with SequenceSet.[]" do
    result = StoreResult.new([:a], modified: "7,9")
    assert_equal SequenceSet["7,9"], result.modified
    assert result.rejected?
    refute result.complete?
  end

  test ".new accepts a SequenceSet and freezes it" do
    set = SequenceSet["7,9"]
    result = StoreResult.new([:a], modified: set)
    assert_equal set, result.modified
    assert result.modified.frozen?
  end

  test ".new rejects '*' in modified" do
    assert_raise DataFormatError do
      StoreResult.new([:a], modified: "*")
    end
  end

  test ".[] and .new are equivalent" do
    assert_equal StoreResult.new([:a, :b], modified: "9"),
                 StoreResult[:a, :b, modified: "9"]
    assert_equal StoreResult.new([:a, :b]),
                 StoreResult[:a, :b]
  end

  test "behaves like an Array of fetches" do
    result = StoreResult[1, 2, 3, modified: "9"]
    assert_equal [1, 2, 3], result.to_a
    assert_equal 3, result.size
    assert_equal 1, result.first
    assert_kind_of Array, result
  end

  test "#== compares fetches and modified" do
    assert_equal StoreResult[1, 2, modified: "9"],
                 StoreResult[1, 2, modified: "9"]
    refute_equal StoreResult[1, 2, modified: "9"],
                 StoreResult[1, 2]
    refute_equal StoreResult[1, 2],
                 StoreResult[1, 2, modified: "9"]
  end

  test "#== compares with plain Arrays only when modified is empty" do
    assert_equal StoreResult[1, 2], [1, 2]
    assert_equal [1, 2], StoreResult[1, 2]
    refute_equal StoreResult[1, 2, modified: "9"], [1, 2]
  end

  test "#eql? and #hash include modified" do
    result = StoreResult[1, 2, modified: "9"]
    same   = StoreResult[1, 2, modified: "9"]
    assert result.eql?(same)
    assert_equal result.hash, same.hash

    diff = StoreResult[1, 2, modified: "8"]
    refute result.eql?(diff)
    refute_equal result.hash, diff.hash
  end

  test "#eql? does not equate plain Arrays" do
    refute StoreResult[1, 2].eql?([1, 2])
    assert StoreResult[1, 2] == [1, 2]
  end

  test "#inspect includes modified only when nonempty" do
    assert_equal "[1, 2]", StoreResult[1, 2].inspect
    assert_match(/modified: /, StoreResult[1, 2, modified: "9"].inspect)
  end

end
