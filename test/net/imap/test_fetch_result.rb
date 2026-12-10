# frozen_string_literal: true

require "net/imap"
require "test/unit"

class FetchResultTest < Net::IMAP::TestCase
  FetchResult  = Net::IMAP::FetchResult
  VanishedData = Net::IMAP::VanishedData
  SequenceSet  = Net::IMAP::SequenceSet

  test ".new defaults to empty vanished" do
    result = FetchResult.new([:a, :b])
    assert_equal [], result.vanished
    assert_equal SequenceSet.empty, result.vanished_uids
  end

  test ".new accepts VanishedData" do
    vanished = VanishedData["102,104", true]
    result = FetchResult.new([:a], vanished: [vanished])
    assert_equal [vanished], result.vanished
    assert_equal SequenceSet["102,104"], result.vanished_uids
  end

  test ".new rejects non-VanishedData" do
    assert_raise TypeError do
      FetchResult.new([:a], vanished: ["102"])
    end
  end

  test ".new freezes vanished" do
    result = FetchResult.new([:a], vanished: [VanishedData["102", true]])
    assert result.vanished.frozen?
  end

  test ".[] and .new are equivalent" do
    vanished = VanishedData["102", true]
    assert_equal FetchResult.new([:a], vanished: [vanished]),
                 FetchResult[:a, vanished: [vanished]]
  end

  test "#vanished_uids merges every VanishedData" do
    result = FetchResult[1, vanished: [
      VanishedData["102,104", true],
      VanishedData["900", true],
    ]]
    assert_equal SequenceSet["102,104,900"], result.vanished_uids
  end

  test "#== compares fetches and vanished" do
    vanished = VanishedData["102", true]
    assert_equal FetchResult[1, vanished: [vanished]],
                 FetchResult[1, vanished: [vanished]]
    refute_equal FetchResult[1, vanished: [vanished]], FetchResult[1]
  end

  test "#== compares with plain Arrays only when vanished is empty" do
    assert_equal FetchResult[1], [1]
    refute_equal FetchResult[1, vanished: [VanishedData["102", true]]], [1]
  end

  test "#eql? and #hash include vanished" do
    vanished = VanishedData["102", true]
    result = FetchResult[1, vanished: [vanished]]
    same   = FetchResult[1, vanished: [vanished]]
    assert result.eql?(same)
    assert_equal result.hash, same.hash
    refute result.eql?(FetchResult[1])
  end

end
