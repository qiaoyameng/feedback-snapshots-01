# frozen_string_literal: true

require_relative "../helper"
require "tempfile"
require "tmpdir"

class TestCSVArchive < Test::Unit::TestCase
  def default_stream
    <<~CSV
      同字标题说明
      Version:A
      批号,件数,备注
      L1,10,ok
      L2,12,"多
      Version:B
      件数,批号,备注
      陷阱"
      L3,14,"批号,件数,备注"
      Version:B
      件数,批号,备注
      20,L4,b4
      22,L5,b5
      Version:A
      批号,件数,备注
      L6,30,b6
    CSV
  end

  def test_unifies_a_b_a_segments_and_keeps_edition_provenance
    receiver = CSV::Archive::Receiver.run(default_stream)

    assert_equal([1, 2, 3, 4, 5, 6], receiver.records.map(&:sequence))
    assert_equal(%w[A A A B B A], receiver.records.map(&:version))
    assert_equal([1, 1, 1, 2, 2, 3], receiver.records.map(&:segment))

    b_row = receiver.records[3]
    assert_equal({lot: "L4", count: "20", remark: "b4"}, b_row.to_h)
    assert_equal(
      [
        [:lot, 1, "批号"],
        [:count, 0, "件数"],
        [:remark, 2, "备注"],
      ],
      b_row.fields.map { |field| [field.key, field.source_column, field.source_header] },
    )

    a_row = receiver.records.first
    assert_equal(
      [
        [:lot, 0, "批号"],
        [:count, 1, "件数"],
        [:remark, 2, "备注"],
      ],
      a_row.fields.map { |field| [field.key, field.source_column, field.source_header] },
    )
  end

  def test_quoted_remark_faking_signature_and_header_is_one_record
    receiver = CSV::Archive::Receiver.run(default_stream)
    tricky = receiver.records[1]

    assert_equal(1, tricky.segment)
    assert_equal("多\nVersion:B\n件数,批号,备注\n陷阱", tricky[:remark])
    assert_equal(3, receiver.segments.size)
    assert_equal(%w[A B A], receiver.segments.map(&:version))
  end

  def test_value_equal_to_header_text_is_not_a_header
    receiver = CSV::Archive::Receiver.run(default_stream)
    literal = receiver.records[2]

    assert_equal("批号,件数,备注", literal[:remark])
    assert_equal("L3", literal[:lot])
    assert_equal(1, literal.segment)
  end

  def test_each_row_carries_byte_position_that_reproduces_the_raw_record
    stream = default_stream
    receiver = CSV::Archive::Receiver.run(stream)

    receiver.records.each do |record|
      rebuilt = stream.byteslice(record.byte_offset, record.byte_size)
      assert_equal(record.raw_text, rebuilt)
    end

    first = receiver.records.first
    assert_equal("L1,10,ok\n",
                 stream.byteslice(first.byte_offset, first.byte_size))
    assert_equal(4, first.physical_line)
  end

  def test_unknown_tail_version_reports_pending_row_but_keeps_verified_rows
    stream = default_stream + <<~CSV
      Version:C
      新模板,未知
      x,1
    CSV

    receiver = CSV::Archive::Receiver.run(stream)

    assert_not(receiver.verified?)
    assert_equal(6, receiver.records.size)
    assert_equal("C", receiver.unknown.version)
    assert_equal(7, receiver.unknown.next_sequence)
    assert_equal(stream.b.index("Version:C"), receiver.unknown.byte_offset)
    assert_equal(
      "Version:C\n",
      stream.b.byteslice(receiver.unknown.byte_offset,
                         receiver.unknown.raw_line.bytesize),
    )
  end

  def test_first_usable_row_is_yielded_before_eof
    reader, writer = IO.pipe
    yielded = Queue.new

    thread = Thread.new do
      CSV::Archive::Receiver.run(reader) do |record|
        yielded.push(record.sequence)
      end
    end

    writer.write("Version:A\n批号,件数,备注\n")
    writer.write("L1,10,ok\n")
    assert_equal(1, yielded.pop)

    writer.write("L2,12,ok\n")
    assert_equal(2, yielded.pop)

    writer.close
    thread.join
  end

  def test_preamble_note_is_archived_separately
    receiver = CSV::Archive::Receiver.run(default_stream)

    assert_equal([["同字标题说明"]], receiver.preamble.map(&:cells))
    note = receiver.preamble.first
    assert_equal(1, note.physical_line)
    assert_equal(0, note.byte_offset)
  end

  def test_duplicate_template_columns_are_distinguished_by_position
    schema = CSV::Archive::Schema.new(
      template_columns: [
        {key: :first, name: "名称"},
        {key: :second, name: "名称"},
      ],
      versions: {
        "N" => {headers: ["名称", "名称"], map: [0, 1]},
      },
    )
    stream = "Version:N\n名称,名称\na,b\n"
    receiver = CSV::Archive::Receiver.run(stream, schema: schema)

    record = receiver.records.first
    assert_equal("a", record[:first])
    assert_equal("b", record[:second])
    assert_equal([0, 1], record.fields.map(&:template_position))
    assert_equal(["名称", "名称"], record.fields.map(&:name))
  end

  def test_wrong_header_for_declared_edition_raises
    stream = "Version:A\n件数,批号,备注\n10,L1,x\n"

    assert_raise(CSV::Archive::FormatError) do
      CSV::Archive::Receiver.run(stream)
    end
  end

  def test_quoted_single_field_looking_like_signature_is_data
    stream = "Version:A\n批号,件数,备注\n\"Version:B\"\n"
    receiver = CSV::Archive::Receiver.run(stream)

    assert_equal(1, receiver.segments.size)
    assert_equal(1, receiver.records.size)
    assert_equal("Version:B", receiver.records.first[:lot])
  end

  def test_receiving_table_carries_edition_and_source_positions
    receiver = CSV::Archive::Receiver.run(default_stream)
    table = receiver.receipts

    assert_equal(6, table.size)
    b_row = table[3]
    assert_equal("B", b_row[:version])
    assert_equal({lot: "L4", count: "20", remark: "b4"}, b_row[:fields])
    assert_equal({lot: 1, count: 0, remark: 2}, b_row[:source_columns])
    assert_equal(12, b_row[:physical_line])
  end

  def test_crlf_physical_line_accounting
    stream = "Version:A\r\n批号,件数,备注\r\nL1,10,ok\r\n"
    receiver = CSV::Archive::Receiver.run(stream)
    record = receiver.records.first

    assert_equal(3, record.physical_line)
    assert_equal(stream.byteslice(record.byte_offset, record.byte_size),
                 record.raw_text)
  end

  def test_file_io_byte_offsets_match_disk
    Tempfile.create(["archive", ".csv"]) do |file|
      file.write(default_stream)
      file.flush
      file.rewind

      receiver = CSV::Archive::Receiver.run(file)
      content = File.binread(file.path)
      receiver.records.each do |record|
        on_disk = content.byteslice(record.byte_offset, record.byte_size)
        assert_equal(record.raw_text.b, on_disk)
      end
    end
  end
end

class TestCSVArchiveRecovery < Test::Unit::TestCase
  class Downstream
    attr_reader :published, :completed

    def initialize(held: [])
      @published = []
      @completed = []
      @held = held
    end

    def publish(record)
      raise "double publish of business row #{record.sequence}" if
        @published.include?(record.sequence)
      @published << record.sequence
      "token-#{record.sequence}"
    end

    def complete_answer(token)
      @completed << token
    end

    def held_sequences
      @held
    end
  end

  def test_recovery_only_completes_answer_for_row_held_downstream
    Dir.mktmpdir do |dir|
      ledger_path = File.join(dir, "ledger.json")
      stream = <<~CSV
        Version:A
        批号,件数,备注
        L1,10,a
        L2,20,b
        L3,30,c
      CSV

      ledger = CSV::Archive::Ledger.new(ledger_path)
      first = CSV::Archive::Receiver.run(stream).records
      ledger.mark_sent(first[0], "token-1")
      ledger.complete_ack(first[0], "token-1")
      ledger.mark_sent(first[1], "token-2")

      reopened = CSV::Archive::Ledger.new(ledger_path)
      downstream = Downstream.new(held: [2])
      dispatcher = CSV::Archive::Dispatcher.new(
        ledger: reopened,
        downstream: downstream,
        held_sequences: [2],
      )
      dispatcher.run(stream)

      assert_equal([3], downstream.published)
      assert_equal(["token-2"], downstream.completed)
      assert_equal([2], dispatcher.recovered)
      assert_equal([3], dispatcher.delivered)
      assert_equal([1], dispatcher.skipped)
      assert(reopened.acknowledged?(2))
    end
  end

  def test_reconcile_lists_missing_acks_with_original_positions
    ledger = CSV::Archive::Ledger.new
    records = CSV::Archive::Receiver.run(<<~CSV).records
      Version:A
      批号,件数,备注
      L1,10,a
      L2,20,b
    CSV
    ledger.mark_sent(records[0], "t1")
    ledger.complete_ack(records[0], "t1")
    ledger.mark_sent(records[1], "t2")

    result = ledger.reconcile([1, 2])

    assert_equal([2], result[:missing_acks].map { |item| item[:sequence] })
    assert_equal("t2", result[:missing_acks].first[:token])
    assert_equal(records[1].byte_offset,
                 result[:missing_acks].first[:position]["byte_offset"])
    assert_equal([], result[:unknown_to_ledger])
    assert_equal([], result[:absent_downstream])
  end

  def test_added_stream_title_shifts_positions_but_keeps_identity
    Dir.mktmpdir do |dir|
      ledger_path = File.join(dir, "ledger.json")
      original = "Version:A\n批号,件数,备注\nL1,10,a\n"
      records = CSV::Archive::Receiver.run(original).records

      ledger = CSV::Archive::Ledger.new(ledger_path)
      ledger.mark_sent(records.first, "t1")
      ledger.complete_ack(records.first, "t1")
      original_position = ledger.original_position_of(1).dup

      shifted = "同字标题说明\n" + original
      reopened = CSV::Archive::Ledger.new(ledger_path)
      dispatcher = CSV::Archive::Dispatcher.new(
        ledger: reopened,
        downstream: Downstream.new,
      )
      dispatcher.run(shifted)

      assert_equal([1], reopened.drifted)
      assert_equal(original_position, reopened.original_position_of(1))
      assert_not_equal(original_position, reopened.latest_position_of(1))
      assert_equal([], dispatcher.delivered)
      assert_equal([1], dispatcher.skipped)
    end
  end

  def test_content_change_at_same_number_raises
    ledger = CSV::Archive::Ledger.new
    original = CSV::Archive::Receiver.run(
      "Version:A\n批号,件数,备注\nL1,10,a\n",
    ).records.first
    ledger.mark_sent(original, "t1")

    changed = CSV::Archive::Receiver.run(
      "Version:A\n批号,件数,备注\nL1,99,a\n",
    ).records.first

    assert_raise(CSV::Archive::PositionMismatch) do
      ledger.check_in(changed)
    end
  end

  def test_ledger_round_trips_through_disk
    Dir.mktmpdir do |dir|
      ledger_path = File.join(dir, "ledger.json")
      record = CSV::Archive::Receiver.run(
        "Version:A\n批号,件数,备注\nL1,10,a\n",
      ).records.first

      writer = CSV::Archive::Ledger.new(ledger_path)
      writer.mark_sent(record, "t1")

      reader = CSV::Archive::Ledger.new(ledger_path)
      assert(reader.received?(1))
      assert_not(reader.acknowledged?(1))
      assert_equal("t1", reader.token_of(1))
      assert_equal(record.byte_offset,
                   reader.original_position_of(1)["byte_offset"])
    end
  end

  def test_segment_receipts_and_coverage_ranges
    receiver = CSV::Archive::Receiver.run(<<~CSV)
      Version:A
      批号,件数,备注
      L1,10,a
      Version:B
      件数,批号,备注
      20,L2,b
    CSV

    assert_equal(
      [[1, 1], [2, 2]],
      receiver.coverage[:segments].map { |segment|
        [segment[:first_sequence], segment[:last_sequence]]
      },
    )
    assert_equal([1, 2], [receiver.coverage[:first_sequence],
                          receiver.coverage[:last_sequence]])
  end
end
