# -*- coding: utf-8 -*-
# frozen_string_literal: true

require_relative "../helper"

class TestCSVArchive < Test::Unit::TestCase
  def setup
    super
    @headers = ["id", "note", "count"]
    @types = ["identifier", "text", "integer"]
    @options = {
      headers: @headers,
      types: @types,
      identity: "id",
    }
  end

  def read(scroll, **options)
    CSV::Archive.read(scroll, **@options.merge(options))
  end

  def test_identifier_keeps_leading_zeros_count_is_integer
    records = read(%Q{"007","note",007\n})
    assert_equal("007", records[0].identity)
    assert_equal("007", records[0].fields[0].value)
    assert_equal(:identifier, records[0].fields[0].type)
    assert_predicate(records[0].fields[0], :quoted?)
    assert_equal(7, records[0].fields[2].value)
    assert_equal(:integer, records[0].fields[2].type)
    assert_not_predicate(records[0].fields[2], :quoted?)
  end

  def test_note_with_comma_crlf_and_paired_quotes
    scroll = "\"A1\",\"a,b\r\nc\"\"d\",1\r\n"
    records = read(scroll)
    record = records[0]
    assert_equal("a,b\r\nc\"d", record["note"])
    assert_equal(2, record.end_line_number)
    assert_equal(1, record.line_number)
    assert_equal(scroll.bytesize, record.end_offset)
    assert_equal(scroll, record.raw)
  end

  def test_field_byte_ranges_cover_raw_scroll
    scroll = "\"A1\",\"a,b\",1\r\n"
    record = read(scroll)[0]
    assert_equal(0, record.fields[0].offset)
    assert_equal(4, record.fields[0].bytesize)
    assert_equal(0...4, record.fields[0].byte_range)
    assert_equal(5, record.fields[1].offset)
    assert_equal(5...10, record.fields[1].byte_range)
    assert_equal(11, record.fields[2].offset)
  end

  def test_blank_quoted_note_and_000_are_distinct
    scroll = %Q{"E1","",0\n"E2",,0\n"E3","000",000\n}
    records = read(scroll)
    assert_equal(["E1", "E2", "E3"], records.collect(&:identity))

    empty_note = records[0]["note"]
    blank_note = records[1]["note"]
    zero_note = records[2]["note"]

    assert_equal("", empty_note)
    assert_not_nil(empty_note)
    assert_nil(blank_note)
    assert_equal("000", zero_note)
    assert_equal(0, records[2]["count"])
  end

  def test_reopen_preserves_empty_blank_and_000
    scroll = %Q{"E1","",0\n"E2",,0\n"E3","000",000\n}
    records = read(scroll)
    output = String.new
    writer = CSV::Archive.writer(output, column_order: @headers)
    records.each {|record| writer << record}
    reopened = read(output)
    reopened.each do |record|
      assert_equal(record.identity, record.fields[0].value)
    end
    assert_equal("", reopened[0]["note"])
    assert_not_equal(nil, reopened[0]["note"])
    assert_nil(reopened[1]["note"])
    assert_equal("000", reopened[2]["note"])
    assert_predicate(reopened[2].fields[1], :quoted?)
  end

  def test_multiline_record_has_physical_line_range
    scroll = "\"A1\",\"line one\r\nline two\",1\r\n\"B1\",\"x\",2\r\n"
    records = read(scroll)
    assert_predicate(records[0], :multiline?)
    assert_operator(records[0].end_line_number, :>, records[0].line_number)
    assert_equal(records[0].end_offset, records[1].offset)
    assert_equal(2, records[0].end_line_number)
    assert_equal(3, records[1].line_number)
  end

  def test_unclosed_note_stays_pending
    scroll = %Q{"A1","first",1\n"B1","open note}
    reader = CSV::Archive.reader(**@options)
    reader.feed(scroll)
    assert_equal("A1", reader.next_record.identity)
    assert_nil(reader.next_record)
    assert_predicate(reader, :pending?)

    boundary = reader.pending.offset
    error = assert_raise(CSV::Archive::IncompleteRecordError) do
      reader.finish
    end
    assert_equal(boundary, error.offset)
    assert_equal(2, error.line_number)
  end

  def test_page_at_boundary_completes_pending_record
    partial = %Q{"A1","first",1\n"B1","open note}
    reader = CSV::Archive.reader(**@options)
    reader.feed(partial)
    reader.next_record
    boundary = reader.pending.offset
    page = CSV::Archive.page(%Q{",9\n"C1","after",3\n}, offset: boundary, prefix: "note")
    # The page continues B's note, closes it, then supplies B's count.
    reader.continue(page)

    records = reader.records
    assert_equal(["A1", "B1", "C1"], records.collect(&:identity))
    assert_equal("open note", records[1]["note"].force_encoding("UTF-8"))
    assert_equal(9, records[1]["count"])
    assert_equal(boundary, records[1].offset)
    assert_equal(boundary + page.data.bytesize, records[2].offset)
  end

  def test_page_mismatch_reports_original_position_and_line
    partial = %Q{"A1","first",1\n"B1","open note}
    reader = CSV::Archive.reader(**@options)
    reader.feed(partial)
    reader.next_record

    boundary = reader.pending.offset
    error = assert_raise(CSV::Archive::MismatchError) do
      reader.continue(CSV::Archive.page(",9\n", offset: boundary, prefix: "nope"))
    end
    assert_equal(boundary, error.offset)
    assert_equal(2, error.line_number)
    assert_match(/prefix/, error.message)
  end

  def test_page_at_wrong_offset_reports_original_position
    partial = %Q{"A1","first",1\n"B1","open note}
    reader = CSV::Archive.reader(**@options)
    reader.feed(partial)
    reader.next_record

    boundary = reader.pending.offset
    error = assert_raise(CSV::Archive::MismatchError) do
      reader.continue(CSV::Archive.page(",9\n", offset: boundary + 1))
    end
    assert_equal(boundary + 1, error.offset)
    assert_equal(2, error.line_number)
  end

  def test_full_page_may_replace_the_partial_head
    partial = %Q{"A1","first",1\n"B1","open note}
    reader = CSV::Archive.reader(**@options)
    reader.feed(partial)
    reader.next_record
    boundary = reader.pending.offset
    page = CSV::Archive.page(%Q{"B1","open note",9\n"C1","after",3\n},
                             offset: boundary,
                             prefix: "note",
                             receipt: reader.last_receipt)
    reader.continue(page)
    records = reader.records
    assert_equal(["A1", "B1", "C1"], records.collect(&:identity))
    assert_equal(9, records[1]["count"])
  end

  def test_receipt_is_stable_across_quotes_and_reordering
    a = read(%Q{"A1","first",1\n})[0]
    b = read(%Q{A1,first,1\n})[0]
    assert_equal(a.receipt, b.receipt)
  end
end
