# frozen_string_literal: true

require "archive_intake"
require "test/unit"
require "tmpdir"

class ArchiveIntakeTest < Test::Unit::TestCase
  def setup
    @dir = Dir.mktmpdir("archive-intake")
    @session = ArchiveIntake::Session.new(root: @dir)
  end

  def teardown
    FileUtils.remove_entry(@dir) if @dir && File.exist?(@dir)
  end

  def note(date:, archive_id:, version:, bytes:)
    {
      date: date,
      archive_id: archive_id,
      version: version,
      sha256: ArchiveIntake::EvidenceStore.digest(bytes)
    }
  end

  def test_parses_handover_note_in_textual_and_csv_forms
    digest = ArchiveIntake::EvidenceStore.digest("payload")
    text = "日期: 2026-12-01\n档号: A-001\n版次: v2\nSHA-256: #{digest}\n"
    parsed = ArchiveIntake::HandoverNote.coerce(text)
    assert_equal("2026-12-01", parsed.date)
    assert_equal("A-001", parsed.archive_id)
    assert_equal(2, parsed.version)
    assert_equal(digest, parsed.sha256)

    csv = "date,archive_id,version,sha256\n20261201,A-001,v2,#{digest}\n"
    parsed = ArchiveIntake::HandoverNote.coerce(csv)
    assert_equal("2026-12-01", parsed.date)
    assert_equal(2, parsed.version)
  end

  def test_complete_data_reused_when_same_revision_note_arrives_later
    bytes = "same payload"
    @session.receive_data(path: "P.csv", bytes: bytes, complete: true,
                          declared_size: bytes.bytesize)
    receipt = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-01", archive_id: "A-1",
                                 version: 1, bytes: bytes)
    )

    assert_equal(:issued, receipt.status)
    assert_true(receipt.issued?)
    assert_equal("complete payload digest matches handover note",
                 receipt.details["reason"])
    assert_equal("published", receipt.item["publication"])
    assert_equal(1, receipt.item["issued_version"])
  end

  def test_same_length_different_bytes_is_complete_but_mismatched
    v1 = "A" * 16
    v2 = "B" * 16
    @session.receive_data(path: "P.csv", bytes: v2, complete: true,
                          declared_size: v1.bytesize)
    note_receipt = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-02", archive_id: "A-2",
                                 version: 1, bytes: v1)
    )

    finalized = @session.receipts_for(date: "2026-12-02", archive_id: "A-2").last
    assert_equal(:complete_but_mismatched, finalized.status)
    assert_true(finalized.complete_but_mismatched?)
    assert_equal(:complete_but_mismatched, note_receipt.status)
    assert_equal("pending_review", note_receipt.item["publication"])
    assert_equal(note_receipt.expected_sha256, finalized.expected_sha256)
    assert_equal(note_receipt.actual_sha256, finalized.actual_sha256)
    assert_not_equal(finalized.expected_sha256, finalized.actual_sha256)
    assert_equal(v2.bytesize, finalized.size)
  end

  def test_partial_v3_is_not_admitted_and_previous_v2_is_reused
    v2 = "V2-PAYLOAD-0123456789"
    v3 = "V3-PAYLOAD-0123456789-EXPECTED"
    half_v3 = v3[0, v3.bytesize / 2]

    @session.receive_data(path: "P.csv", bytes: v2, complete: true,
                          declared_size: v2.bytesize)
    first = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-03", archive_id: "A-3",
                                 version: 2, bytes: v2)
    )
    assert_true(first.issued?)

    second = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-03", archive_id: "A-3",
                                 version: 2, bytes: v2)
    )
    assert_true(second.issued?)

    partial = @session.receive_data(path: "P.csv", bytes: half_v3,
                                    complete: false, declared_size: v3.bytesize)
    assert_equal(:partial, partial.status, "third transfer is a partial")
    assert_true(partial.partial?)
    assert_equal(half_v3.bytesize, partial.size)

    item = @session.item(date: "2026-12-03", archive_id: "A-3")
    assert_equal("published", item.publication)
    assert_equal(2, item.issued_version)
    assert_equal(ArchiveIntake::EvidenceStore.digest(v2), item.issued_sha256)
  end

  def test_v3_note_with_partial_v3_stays_missing
    v3 = "V3-PAYLOAD-0123456789-EXPECTED"
    half_v3 = v3[0, v3.bytesize / 2]

    @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-04", archive_id: "A-4",
                                 version: 3, bytes: v3)
    )
    receipt = @session.receive_data(path: "P.csv", bytes: half_v3,
                                    complete: false, declared_size: v3.bytesize)

    assert_equal(:partial, receipt.status)
    item = @session.item(date: "2026-12-04", archive_id: "A-4")
    assert_equal("awaiting_data", item.publication)
    assert_nil(item.issued_version)
    assert_false(@session.storage.complete?(ArchiveIntake::EvidenceStore.digest(v3)))
    assert_false(@session.storage.complete?(ArchiveIntake::EvidenceStore.digest(half_v3)))
  end

  def test_same_digest_on_different_date_is_isolated
    bytes = "shared digest"
    digest = ArchiveIntake::EvidenceStore.digest(bytes)

    first = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-05", archive_id: "A-5",
                                 version: 1, bytes: bytes)
    )
    assert_equal(:missing, first.status)

    data = @session.receive_data(path: "P.csv", bytes: bytes, complete: true,
                                 declared_size: bytes.bytesize,
                                 date: "2026-12-05", archive_id: "A-5")
    assert_equal(:issued, data.status)
    assert_equal("2026-12-05", data.date)

    # A-6 shares the same bytes, but it is a different archive number: it
    # must not inherit A-5's publication even though the digest is identical.
    second = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-06", archive_id: "A-6",
                                 version: 1, bytes: bytes)
    )
    assert_equal(:missing, second.status)

    item_5 = @session.item(date: "2026-12-05", archive_id: "A-5")
    item_6 = @session.item(date: "2026-12-06", archive_id: "A-6")
    assert_equal("published", item_5.publication)
    assert_equal("awaiting_data", item_6.publication)
    assert_equal(digest, item_5.issued_sha256)
    assert_equal(digest, item_6.expected_sha256)
    assert_nil(item_6.issued_sha256)
  end

  def test_same_digest_on_different_dates_keeps_independent_states
    bytes = "shared publish and review"
    digest = ArchiveIntake::EvidenceStore.digest(bytes)

    @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-05", archive_id: "A-5",
                                 version: 1, bytes: bytes)
    )
    @session.receive_data(path: "P.csv", bytes: bytes, complete: true,
                          declared_size: bytes.bytesize,
                          date: "2026-12-05", archive_id: "A-5")

    mismatched = "other bytes same size".ljust(bytes.bytesize, "!")
    @session.receive_data(path: "P.csv", bytes: mismatched, complete: true,
                          declared_size: bytes.bytesize,
                          date: "2026-12-06", archive_id: "A-6")
    @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-06", archive_id: "A-6",
                                 version: 1, bytes: bytes)
    )

    item_5 = @session.item(date: "2026-12-05", archive_id: "A-5")
    item_6 = @session.item(date: "2026-12-06", archive_id: "A-6")
    assert_equal("published", item_5.publication)
    assert_equal("pending_review", item_6.publication)
    assert_equal(digest, item_6.expected_sha256)
    assert_not_equal(digest, item_6.received_sha256)
  end

  def test_late_v1_note_does_not_change_issued_v2_and_history_is_auditable
    v1 = "V1-PAYLOAD-0123456789"
    v2 = "V2-PAYLOAD-0123456789"
    @session.receive_data(path: "P.csv", bytes: v2, complete: true,
                          declared_size: v2.bytesize)
    issued = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-07", archive_id: "A-7",
                                 version: 2, bytes: v2)
    )
    assert_true(issued.issued?)

    check = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-07", archive_id: "A-7",
                                 version: 1, bytes: v1)
    )
    assert_true(check.already_issued? || check.stale?)

    item = @session.item(date: "2026-12-07", archive_id: "A-7")
    assert_equal(2, item.issued_version)
    assert_equal(ArchiveIntake::EvidenceStore.digest(v2), item.issued_sha256)
    assert_equal("published", item.publication)

    history = @session.history(date: "2026-12-07", archive_id: "A-7")
    assert_equal(2, history.length)
    assert_equal(%w[2 1], history.map { |row| row["version"].to_s })
    assert_equal("issued", history.first["status"])
    assert_equal(ArchiveIntake::EvidenceStore.digest(v1),
                 history.last["expected_sha256"])
    assert_not_nil(history.last["events"])
  end

  def test_receipts_expose_missing_mismatch_and_issued_distinctly
    missing = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-08", archive_id: "A-8",
                                 version: 1, bytes: "not here")
    )
    assert_equal(:missing, missing.status)
    assert_equal("缺件", missing.status_label)

    data = @session.receive_data(path: "P.csv", bytes: "wrong bytes here",
                                 complete: true, declared_size: 16)
    mismatch = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-08", archive_id: "A-8",
                                 version: 1, bytes: "not here")
    )
    assert_equal(:complete_but_mismatched, data.status)
    assert_equal("完整但不匹配", data.status_label)
    assert_equal(:complete_but_mismatched, mismatch.status)
    assert_equal("pending_review", mismatch.publication)

    issued = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-08", archive_id: "A-8",
                                 version: 2, bytes: "wrong bytes here")
    )
    assert_equal(:issued, issued.status)
    assert_equal("已出件", issued.status_label)

    history = @session.history(date: "2026-12-08", archive_id: "A-8")
    assert_equal(%w[missing complete_but_mismatched issued],
                 history.map { |row| row["status"] })
  end

  def test_note_arrives_after_partial_v2_and_complete_v2_can_be_retried
    v2 = "V2-COMPLETE-0123456789"
    half = v2[0, v2.bytesize / 2]
    stale_partial = @session.receive_data(path: "P.csv", bytes: half,
                                          complete: false,
                                          declared_size: v2.bytesize)
    assert_equal(:partial, stale_partial.status)

    issued = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-09", archive_id: "A-9",
                                 version: 2, bytes: v2)
    )
    assert_equal(:missing, issued.status)

    retried = @session.receive_data(path: "P.csv", bytes: v2, complete: true,
                                    declared_size: v2.bytesize)
    assert_equal(:issued, retried.status)
    assert_equal("published", retried.item["publication"])
  end

  def test_note_parse_requires_sha_and_positive_version
    assert_raise(ArchiveIntake::InvalidNote) do
      ArchiveIntake::HandoverNote.coerce(
        date: "2026-12-10", archive_id: "A-10", version: 0, sha256: "x" * 64
      )
    end

    assert_raise(ArchiveIntake::InvalidNote) do
      ArchiveIntake::HandoverNote.coerce(
        date: "2026-12-10", archive_id: "A-10", version: 1, sha256: "x" * 63
      )
    end
  end

  def test_v1_note_with_same_length_v2_payload_is_held_then_reused
    v1 = "V1-PAYLOAD-0123456789"
    v2 = "V2-PAYLOAD-0123456789"
    assert_equal(v1.bytesize, v2.bytesize)

    first = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-11", archive_id: "A-11",
                                 version: 1, bytes: v1)
    )
    assert_equal(:missing, first.status, "day is held: no matching payload")

    delivered = @session.receive_data(path: "P.csv", bytes: v2, complete: true,
                                      declared_size: v1.bytesize)
    assert_equal(:complete_but_mismatched, delivered.status)
    assert_equal("pending_review", delivered.item["publication"])
    assert_true(@session.storage.complete?(
      ArchiveIntake::EvidenceStore.digest(v2)
    ), "complete v2 evidence is retained")

    item = @session.item(date: "2026-12-11", archive_id: "A-11")
    assert_equal("pending_review", item.publication)
    assert_nil(item.issued_version)
    assert_equal(ArchiveIntake::EvidenceStore.digest(v1), item.expected_sha256)
    assert_equal(ArchiveIntake::EvidenceStore.digest(v2), item.received_sha256)
  end

  def test_v2_note_after_complete_v2_is_reused_for_issue
    v1 = "V1-PAYLOAD-0123456789"
    v2 = "V2-PAYLOAD-0123456789"
    @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-12", archive_id: "A-12",
                                 version: 1, bytes: v1)
    )
    @session.receive_data(path: "P.csv", bytes: v2, complete: true,
                          declared_size: v2.bytesize)

    matching = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-12", archive_id: "A-12",
                                 version: 2, bytes: v2)
    )
    assert_true(matching.issued?)
    assert_equal("published", matching.item["publication"])
    assert_equal(2, matching.item["issued_version"])
    assert_equal(ArchiveIntake::EvidenceStore.digest(v2),
                 matching.item["issued_sha256"])
  end

  def test_v3_partial_does_not_downgrade_published_v2
    v2 = "V2-PAYLOAD-0123456789"
    v3 = "V3-PAYLOAD-0123456789-EXPECTED"
    half_v3 = v3[0, v3.bytesize / 2]

    @session.receive_data(path: "P.csv", bytes: v2, complete: true,
                          declared_size: v2.bytesize)
    issued = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-13", archive_id: "A-13",
                                 version: 2, bytes: v2)
    )
    assert_true(issued.issued?)

    item_before = @session.item(date: "2026-12-13", archive_id: "A-13")

    partial = @session.receive_data(path: "P.csv", bytes: half_v3,
                                    complete: false, declared_size: v3.bytesize)
    assert_equal(:partial, partial.status)
    assert_equal("半件（未入账）", partial.status_label)

    item_after = @session.item(date: "2026-12-13", archive_id: "A-13")
    assert_equal(item_before.publication, item_after.publication)
    assert_equal(item_before.issued_version, item_after.issued_version)
    assert_equal(item_before.issued_sha256, item_after.issued_sha256)
    assert_false(@session.storage.complete?(
      ArchiveIntake::EvidenceStore.digest(v3)
    ))
  end

  def test_late_v1_after_v2_can_be_audited_without_overwriting_v2
    v1 = "V1-PAYLOAD-0123456789"
    v2 = "V2-PAYLOAD-0123456789"
    @session.receive_data(path: "P.csv", bytes: v2, complete: true,
                          declared_size: v2.bytesize)
    issued = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-14", archive_id: "A-14",
                                 version: 2, bytes: v2)
    )
    assert_true(issued.issued?)

    late = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-14", archive_id: "A-14",
                                 version: 1, bytes: v1)
    )
    assert_equal(:stale, late.status)
    assert_equal("过期版次", late.status_label)

    item = @session.item(date: "2026-12-14", archive_id: "A-14")
    assert_equal(2, item.issued_version)
    assert_equal(ArchiveIntake::EvidenceStore.digest(v2), item.issued_sha256)
    assert_equal("published", item.publication)

    history = @session.history(date: "2026-12-14", archive_id: "A-14")
    assert_equal(%w[2 1], history.map { |row| row["version"].to_s })
    assert_equal("issued", history[0]["status"])
    assert_equal("stale", history[1]["status"])
    assert_equal(ArchiveIntake::EvidenceStore.digest(v1),
                 history[1]["expected_sha256"])
    assert_equal("过期版次", history[1]["status_label"])
    assert_false(history[1]["events"].empty?)
  end

  def test_partial_never_satisfies_any_note
    bytes = "COMPLETE-PAYLOAD-0123456789".freeze
    half = bytes[0, bytes.bytesize / 2]

    @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-15", archive_id: "A-15",
                                 version: 1, bytes: bytes)
    )
    partial = @session.receive_data(path: "P.csv", bytes: half,
                                    complete: false,
                                    declared_size: bytes.bytesize)
    assert_equal(:partial, partial.status)

    item = @session.item(date: "2026-12-15", archive_id: "A-15")
    assert_equal("awaiting_data", item.publication)
    assert_nil(item.issued_version)
    refute(@session.storage.complete?(ArchiveIntake::EvidenceStore.digest(half)))
  end

  def test_same_archive_number_reuses_evidence_across_dates
    bytes = "CROSS-DATE-PAYLOAD-0123456789"
    digest = ArchiveIntake::EvidenceStore.digest(bytes)

    first = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-18", archive_id: "A-18",
                                 version: 1, bytes: bytes)
    )
    assert_equal(:missing, first.status)
    @session.receive_data(path: "P.csv", bytes: bytes, complete: true,
                          declared_size: bytes.bytesize,
                          date: "2026-12-18", archive_id: "A-18")
    assert_equal("published",
                 @session.item(date: "2026-12-18", archive_id: "A-18").publication)

    second = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-19", archive_id: "A-18",
                                 version: 1, bytes: bytes)
    )
    assert_true(second.issued?)
    assert_equal("2026-12-18", second.details["source_date"])
    assert_equal("published",
                 @session.item(date: "2026-12-19", archive_id: "A-18").publication)
    assert_equal(digest,
                 @session.item(date: "2026-12-19", archive_id: "A-18").issued_sha256)
  end

  def test_same_digest_different_archive_numbers_each_hold_their_own_state
    bytes = "PAYLOAD-FOR-BOTH-0123456789"
    digest = ArchiveIntake::EvidenceStore.digest(bytes)

    @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-20", archive_id: "A-20",
                                 version: 1, bytes: bytes)
    )
    @session.receive_data(path: "P.csv", bytes: bytes, complete: true,
                          declared_size: bytes.bytesize,
                          date: "2026-12-20", archive_id: "A-20")

    other = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-21", archive_id: "B-21",
                                 version: 1, bytes: bytes)
    )
    assert_equal(:missing, other.status)
    assert_equal(digest, other.expected_sha256)

    assert_equal("published",
                 @session.item(date: "2026-12-20", archive_id: "A-20").publication)
    assert_equal("awaiting_data",
                 @session.item(date: "2026-12-21", archive_id: "B-21").publication)
  end

  def test_narrative_v1_v2_v2_v3_partial_v1_sequence
    v1 = "NARRATIVE-V1-0123456789"
    v2 = "NARRATIVE-V2-0123456789"
    v3 = "NARRATIVE-V3-0123456789-LONGER"
    refute_equal(v1.bytesize, v3.bytesize)

    # Day 1: matching v1 note, but the data port has been switched to a v2 of
    # the same length. The day is held, and the complete v2 is kept as
    # evidence.
    v1_note = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-16", archive_id: "A-16",
                                 version: 1, bytes: v1)
    )
    assert_equal(:missing, v1_note.status)

    v2_data = @session.receive_data(path: "P.csv", bytes: v2, complete: true,
                                    declared_size: v1.bytesize)
    assert_equal(:complete_but_mismatched, v2_data.status)
    assert_equal("pending_review", v2_data.publication)

    # Day 1 later: a matching v2 note arrives. The retained v2 payload is
    # reused and issued.
    v2_note = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-16", archive_id: "A-16",
                                 version: 2, bytes: v2)
    )
    assert_true(v2_note.issued?)
    assert_equal(2, v2_note.item["issued_version"])

    # Day 2: another matching v2 note. The port sends v3 and breaks before
    # the end. The matching note is fulfilled from the previously retained
    # v2, and the half v3 is never admitted.
    second_v2_note = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-17", archive_id: "A-16",
                                 version: 2, bytes: v2)
    )
    assert_true(second_v2_note.issued?)
    assert_equal("complete payload retained for the same archive number",
                 second_v2_note.details["reason"])
    assert_equal("2026-12-16", second_v2_note.details["source_date"])
    assert_equal(ArchiveIntake::EvidenceStore.digest(v2),
                 second_v2_note.item["issued_sha256"])

    half_v3 = v3[0, v3.bytesize / 2]
    v3_partial = @session.receive_data(path: "P.csv", bytes: half_v3,
                                       complete: false,
                                       declared_size: v3.bytesize,
                                       date: "2026-12-17",
                                       archive_id: "A-16")
    assert_equal(:partial, v3_partial.status)
    refute(@session.storage.complete?(ArchiveIntake::EvidenceStore.digest(v3)))
    assert_equal("published",
                 @session.item(date: "2026-12-16", archive_id: "A-16").publication)
    assert_equal("published",
                 @session.item(date: "2026-12-17", archive_id: "A-16").publication)

    # A late duplicate v1 note cannot rewrite the issued v2.
    late_v1 = @session.receive_note(
      path: "P.ready", note: note(date: "2026-12-16", archive_id: "A-16",
                                 version: 1, bytes: v1)
    )
    assert_equal(:stale, late_v1.status)
    item = @session.item(date: "2026-12-16", archive_id: "A-16")
    assert_equal(2, item.issued_version)
    assert_equal(ArchiveIntake::EvidenceStore.digest(v2), item.issued_sha256)

    history = @session.history(date: "2026-12-16", archive_id: "A-16")
    assert_equal(%w[1 2 1], history.map { |row| row["version"].to_s })
    assert_equal(%w[missing issued stale], history.map { |row| row["status"] })
  end
end
