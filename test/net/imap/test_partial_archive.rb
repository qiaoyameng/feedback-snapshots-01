# frozen_string_literal: true

require "test/unit"
require "tmpdir"
require "net/imap"
require "net/imap/quote_archive_scenario"

class PartialArchiveTest < Test::Unit::TestCase
  PA = Net::IMAP::PartialArchive
  Scenario = PA::QuoteArchiveScenario

  def test_span_algebra
    span = PA::Span.new(0, 8)
    assert_equal [0, 8], span.to_a
    assert_true span.include?(4)
    assert_false span.include?(8)
    assert_equal 1, span.intersection(PA::Span.new(4, 5)).length
    assert_equal [PA::Span.new(2, 6)],
                 PA::Span.new(0, 8).subtract([PA::Span.new(0, 2), PA::Span.new(6, 8)])
    assert_equal [[0, 8]], PA::Span.union([PA::Span.new(0, 5), PA::Span.new(5, 8)]).map(&:to_a)
    assert_equal [], PA::Span.new(0, 0).subtract([PA::Span.new(0, 0)])
  end

  def test_round_one_reassembles_outer_abcd_with_overlap_and_retransmit
    results = Scenario.run(root: Dir.mktmpdir("gsb-test-"))
    round = results[:round1]
    outer = round[:outer]

    assert_equal "QUJDRA==", round[:outer_transfer]
    assert_equal "ABCD", round[:outer_content]
    assert_equal :complete, outer.status
    assert_equal 8, outer.storage_bytes
    assert_equal 1, outer.retransmissions
    assert_equal 4, outer.dedup_bytes
    assert_equal [[0, 8]], outer.covered_spans.map(&:to_a)
    assert_equal [], outer.missing_ranges
    assert_equal :retransmitted, round[:ingest][1].action
  end

  def test_inner_same_named_forwarded_part_is_independently_empty
    results = Scenario.run(root: Dir.mktmpdir("gsb-test-"))
    inner = results[:round1][:inner]
    entry = results[:round1][:report].entries.find { |item| item[:identity][:uid] == 102 }

    assert_equal :empty, inner.status
    assert_true inner.empty?
    assert_equal 0, inner.data.bytesize
    assert_equal 0, inner.storage_bytes
    assert_true entry[:deliverable]
    assert_equal 0, entry[:decoded_bytes]
    assert_equal 0, File.size(File.join(results[:round1][:report].run_dir, entry[:path]))
  end

  def test_same_filename_parts_keep_distinct_identities
    scenario = Scenario.new(Dir.mktmpdir)
    outer = scenario.outer_identity
    inner = scenario.inner_identity

    assert_equal "INBOX", outer.mailbox
    assert_equal [2], outer.section
    assert_equal 101, outer.uid
    assert_equal 5, outer.sequence
    assert_equal [1, 2], inner.section
    assert_equal 102, inner.uid
    assert_equal 6, inner.sequence
    assert_equal "quote.pdf", outer.filename
    assert_equal "quote.pdf", inner.filename
    assert_not_equal outer.key, inner.key
    assert_not_equal outer.slug, inner.slug
  end

  def test_gap_ranges_are_precisely_refetchable_and_replays_do_not_grow_storage
    gap = Scenario.run(root: Dir.mktmpdir("gsb-test-"))[:gap_refetch]

    assert_equal [[2, 6]], gap[:gaps_before]
    assert_equal "BODY[3]<2>", gap[:refetch_requests].first[:attr]
    assert_equal 4, gap[:refetch_requests].first[:length]
    assert_equal [], gap[:gaps_after]
    assert_equal "ABCD", gap[:decoded_content]
    assert_equal 8, gap[:storage_bytes]
    assert_equal :retransmitted, gap[:duplicate_action]
    assert_equal 1, gap[:retransmissions]
    assert_equal 8, gap[:part].storage_bytes
  end

  def test_conflicting_overlap_holds_outer_and_lists_range_but_inner_delivers
    results = Scenario.run(root: Dir.mktmpdir("gsb-test-"))
    round = results[:round2]
    outer = round[:outer]

    assert_equal :conflict, outer.status
    assert_true outer.conflicted?
    assert_equal [[4, 5]], round[:conflict_ranges]
    difference = outer.conflicts.first.differences.first
    assert_equal 4, difference[:offset]
    assert_equal 82, difference[:existing]
    assert_equal 87, difference[:incoming]
    assert_equal "QUJDRA==", round[:candidate_transfer]
    assert_equal 1, round[:report].conflict_entries.size
    assert_equal 1, round[:report].delivered_entries.size

    outer_entry = round[:report].entries.find { |item| item[:identity][:uid] == 101 }
    inner_entry = round[:report].entries.find { |item| item[:identity][:uid] == 102 }
    assert_false outer_entry[:deliverable]
    assert_true File.file?(File.join(round[:report].run_dir, outer_entry[:review_path]))
    assert_true File.file?(File.join(round[:report].run_dir, outer_entry[:conflict_report_path]))
    assert_true inner_entry[:deliverable]
    assert_equal 0, inner_entry[:decoded_bytes]
  end

  def test_late_packet_after_label_change_is_history_only
    stale = Scenario.run(root: Dir.mktmpdir("gsb-test-"))[:stale]

    assert_kind_of PA::LateDelivery, stale[:outcome]
    assert_equal :mailbox_label_changed, stale[:outcome].reason
    assert_equal 1, stale[:history].size
    assert_equal "INBOX", stale[:outcome].chunk.identity.mailbox
    assert_equal Scenario::STALE_MAILBOX, stale[:session].mailbox
    assert_true stale[:session].current_round.parts.empty?
    assert_equal 5, stale[:accepted_storage_before_disconnect]

    session = PA::Session.new(mailbox: "INBOX")
    session.disconnect!
    late = session.receive(PA::Chunk.new(
      identity: Scenario.new(Dir.mktmpdir).outer_identity, offset: 0, data: "ABCD",
    ))
    assert_kind_of PA::LateDelivery, late
    assert_equal :disconnected, late.reason
    assert_equal 1, session.history.size
    assert_true session.current_round.parts.empty?
  end

  def test_fetch_adapter_recovers_identity_and_offset_from_response_labels
    fetch_data = Net::IMAP::FetchData.new(5, { "UID" => 101, "BODY[1.2]<4>" => "RA==" })
    chunk = PA::FetchAdapter.chunk_from_fetch(fetch_data, mailbox: "INBOX", filename: "quote.pdf")

    assert_equal [1, 2], chunk.identity.section
    assert_equal 4, chunk.offset
    assert_equal "RA==", chunk.data
    assert_equal 101, chunk.identity.uid
    assert_equal 5, chunk.identity.sequence
    assert_equal "quote.pdf", chunk.identity.filename

    parser = Net::IMAP::ResponseParser.new
    response = parser.parse("* 5 FETCH (UID 101 BODY[2]<0> {5}\r\nQUJDR)\r\n")
    parsed_chunk = PA::FetchAdapter.chunk_from_fetch(response, mailbox: "INBOX")
    assert_equal "QUJDR", parsed_chunk.data
    assert_equal 0, parsed_chunk.offset
  end

  def test_part_catalog_walks_bodystructure_and_discovers_nested_empty_part
    text = Net::IMAP::BodyTypeText.new(
      "TEXT", "PLAIN", nil, nil, nil, "7BIT", 5, 1, nil, nil, nil, nil, nil
    )
    empty_pdf = Net::IMAP::BodyTypeBasic.new(
      "APPLICATION", "PDF", nil, nil, nil, "BASE64", 0, nil,
      Net::IMAP::ContentDisposition.new("ATTACHMENT", { "FILENAME" => "quote.pdf" }),
      nil, nil, nil,
    )
    original = Net::IMAP::BodyTypeMultipart.new("MULTIPART", "MIXED", [text, empty_pdf],
                                                nil, nil, nil, nil, nil)
    message_part = Net::IMAP::BodyTypeMessage.new(
      "MESSAGE", "RFC822", nil, nil, nil, "7BIT", 123, nil, original, 3,
      nil, nil, nil, nil, nil,
    )
    forwarded = Net::IMAP::BodyTypeMultipart.new("MULTIPART", "MIXED", [message_part],
                                                nil, nil, nil, nil, nil)

    descriptors = PA::PartCatalog.describe(
      forwarded, mailbox: "INBOX", uid: 102, sequence: 6
    )
    assert_equal [[1], [1, 1], [1, 2]], descriptors.map(&:section)
    inner = descriptors.find { |descriptor| descriptor.section == [1, 2] }
    assert_equal "quote.pdf", inner.filename
    assert_equal 0, inner.size
    assert_equal "base64", inner.encoding
    assert_true inner.attachment
    assert_equal [inner], PA::PartCatalog.attachments(
      forwarded, mailbox: "INBOX", uid: 102, sequence: 6
    )
    assert_equal "INBOX", inner.identity.mailbox
    assert_equal 102, inner.identity.uid
    assert_equal 6, inner.identity.sequence
  end

  def test_archive_artifacts_and_manifest_are_written
    root = Dir.mktmpdir("gsb-test-archive-")
    Scenario.run(root: root)

    index = JSON.parse(File.read(File.join(root, "manifest.json")))
    assert_equal "gsb-quote-archive-index", index["format"]
    assert_equal "QUJDRA==", index["constants"]["outer_transfer_base64"]
    assert_equal "ABCD", index["constants"]["outer_content"]

    outer_file = File.join(root,
                           "round-1-clean/files/INBOX--uid101--part2/quote.pdf")
    inner_file = File.join(root,
                           "round-1-clean/files/INBOX--uid102--part1_2/quote.pdf")
    assert_equal "ABCD", File.binread(outer_file)
    assert_equal 0, File.size(inner_file)
    assert_true File.file?(File.join(root, "history/late-deliveries.jsonl"))

    conflict_report = File.join(root,
                                 "round-2-conflict/review/INBOX--uid101--part2/conflicts.json")
    report = JSON.parse(File.read(conflict_report))
    assert_equal [[4, 5]], report["conflict_ranges"]
    assert_equal [2], report["identity"]["section"]
  end
end
