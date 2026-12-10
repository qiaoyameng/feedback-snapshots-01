# -*- coding: utf-8 -*-
# frozen_string_literal: true

require_relative "../helper"

class TestCSVArchiveEmitter < Test::Unit::TestCase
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

  def test_emits_incrementally_when_one_record_is_complete
    output = String.new
    emitter = CSV::Archive.emitter(**@options, output: output)
    emitter.feed(%Q{"A1","first",1\n})
    assert_equal(%Q{"A1","first",1\n}, output.force_encoding("UTF-8"))
    assert_equal(["A1"], emitter.records.collect(&:identity))
  end

  def test_incomplete_long_note_is_held_until_window_completes
    output = String.new
    emitter = CSV::Archive.emitter(**@options, output: output, window: 8)
    emitter.feed(%Q{"A1","first",1\n"B1","open note})
    assert_equal(%Q{"A1","first",1\n}, output.force_encoding("UTF-8"))
    assert_predicate(emitter, :pending?)

    boundary = emitter.reader.pending.offset
    emitter.continue(CSV::Archive.page(%Q{",9\n"C1","after",3\n}, offset: boundary, prefix: "note"))
    p = output
    assert_equal(%Q{"A1","first",1\n"B1","open note",9\n"C1","after",3\n}, p)
  end

  def test_reorder_does_not_resend_confirmed_record
    output = String.new
    emitter = CSV::Archive.emitter(**@options, output: output)
    emitter.feed(%Q{"A1","first",1\n})
    a = emitter.records[0]
    emitter.feed(%Q{"A1","first",1\n"B1","second",2\n})
    assert_equal(2, emitter.records.size)
    assert_equal(a.receipt, emitter.records[0].receipt)
    assert_equal(1, output.scan(/A1/).size)
  end

  def test_recovery_does_not_resend_confirmed_record
    output = String.new
    emitter = CSV::Archive.emitter(**@options, output: output)
    partial = %Q{"A1","first",1\n"B1","open note}
    emitter.feed(partial)
    a = emitter.records[0]
    boundary = emitter.reader.pending.offset
    emitter.continue(CSV::Archive.page(%Q{",9\n}, offset: boundary, receipt: a.receipt))
    assert_equal(2, emitter.records.size)
    assert_equal(1, output.scan(/A1/).size)
    assert_equal("sha256:", a.receipt[0, 7])
  end

  def test_column_order_rewrites_output_but_receipt_is_unchanged
    record = CSV::Archive.read(%Q{"007","note",007\n}, **@options)[0]
    writer = CSV::Archive.writer(column_order: ["count", "id", "note"])
    writer << record
    line = writer.string
    assert_equal(%Q{7,"007","note"\n}, line)
    reparsed = CSV::Archive.read(
      line,
      headers: ["count", "id", "note"],
      types: ["integer", "identifier", "text"],
      identity: "id",
    )[0]
    assert_equal("007", reparsed.identity)
    assert_equal(record.receipt, reparsed.receipt)
  end
end
