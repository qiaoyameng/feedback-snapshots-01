# frozen_string_literal: true

require "net/imap"
require "test/unit"

class FetchCollectionTest < Net::IMAP::TestCase
  FetchData = Net::IMAP::FetchData
  UIDFetchData = Net::IMAP::UIDFetchData
  FetchCollection = Net::IMAP::FetchCollection

  test "coalesces metadata-only and partial body responses for the same UID" do
    responses = [
      UIDFetchData.new(5, { "FLAGS" => [:Seen] }),
      UIDFetchData.new(5, { "BODY[1]<0>" => "abc" }),
      UIDFetchData.new(5, { "BODY[1]<3>" => "def" }),
    ]
    merged = FetchCollection.coalesce(responses).first
    assert_equal 1, FetchCollection.coalesce(responses).size
    assert_equal(
      {
        "FLAGS" => [:Seen],
        "BODY[1]<0>" => "abc",
        "BODY[1]<3>" => "def",
      },
      merged.attr
    )
    assert_equal 3, merged.sources.size
    assert_equal 3, merged.source_count
    assert merged.merged?
  end

  test "does not coalesce different UIDs" do
    responses = [
      UIDFetchData.new(5, { "FLAGS" => [:Seen] }),
      UIDFetchData.new(6, { "FLAGS" => [] }),
    ]
    merged = FetchCollection.coalesce(responses)
    assert_equal 2, merged.size
    assert_equal [5, 6], merged.map(&:uid)
    refute merged.any?(&:merged?)
  end

  test "does not coalesce sequence numbers with UIDs" do
    responses = [
      FetchData.new(5, { "FLAGS" => [:Seen] }),
      FetchData.new(1, { "UID" => 5 }),
    ]
    assert_equal 2, FetchCollection.coalesce(responses).size
  end

  test "preserves source responses for each merged attribute" do
    first  = UIDFetchData.new(5, { "FLAGS" => [:Seen] })
    second = UIDFetchData.new(5, { "BODY[1]<0>" => "abc" })
    merged = first.merge(second)
    assert_equal [first, second], merged.sources
    assert_equal [[first, [:Seen]]], merged.sources_for("FLAGS").map { |src, val|
      [src, val]
    }
    assert_same second, merged.source_for("BODY[1]<0>")
  end

  test "merge requires the same message" do
    assert_raise(ArgumentError) do
      UIDFetchData.new(1, {}).merge(UIDFetchData.new(2, {}))
    end
    assert_raise(ArgumentError) do
      FetchData.new(1, {}).merge(UIDFetchData.new(1, {}))
    end
  end

  test "merge raises for non-fetch data" do
    assert_raise(TypeError) { UIDFetchData.new(1, {}).merge(Object.new) }
  end
end
