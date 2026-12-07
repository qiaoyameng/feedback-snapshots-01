# frozen_string_literal: true

require "archive_intake"
require "test/unit"
require "tmpdir"

class CollectionPlanTest < Test::Unit::TestCase
  def setup
    @dir = Dir.mktmpdir("collection-plan")
    @session = ArchiveIntake::Session.new(root: @dir)
    @bytes = "PAYLOAD-0123456789"
    @digest = ArchiveIntake::EvidenceStore.digest(@bytes)
    @note = ArchiveIntake::HandoverNote.new(
      date: "2026-12-01", archive_id: "A-1", version: 1, sha256: @digest
    )
  end

  def teardown
    FileUtils.remove_entry(@dir) if @dir && File.exist?(@dir)
  end

  def test_payload_only_without_note_is_downloaded_then_waits
    listing = [{ name: "P.csv", size: nil }]
    entries = ArchiveIntake::CollectionPlan.build(
      listing: listing, session: @session
    )

    assert_equal(1, entries.length)
    entry = entries.first
    assert_true(entry.payload?)
    assert_equal(:absent, entry.note_state)
    assert_equal(:download, entry.action)
  end

  def test_note_only_without_payload_is_held
    listing = [{ name: "P.ready", size: nil, note: @note }]
    entries = ArchiveIntake::CollectionPlan.build(
      listing: listing, session: @session
    )

    entry = entries.first
    assert_true(entry.note?)
    assert_equal(:unknown, entry.data_state)
  end

  def test_note_with_digest_already_in_store_marks_payload_reusable
    @session.receive_data(path: "P.csv", bytes: @bytes, complete: true,
                          declared_size: @bytes.bytesize)
    listing = [
      { name: "P.ready", note: @note },
      { name: "P.csv", size: nil }
    ]
    entries = ArchiveIntake::CollectionPlan.build(
      listing: listing, session: @session
    )

    note_entry = entries.find(&:note?)
    payload_entry = entries.find(&:payload?)
    assert_equal(:complete, note_entry.data_state)
    assert_equal(:reuse, payload_entry.action)
  end

  def test_size_absent_yet_listing_orders_payload_first
    listing = [
      { name: "P.csv", size: nil },
      { name: "P.ready", note: @note }
    ]
    plan = ArchiveIntake::CollectionPlan.fetch_plan(listing: listing)

    assert_equal(%w[P.csv P.ready], plan.map { |row| row[:name] })
    plan.each do |row|
      assert_nil(row[:size])
      assert_match(/unknown-size/, row[:strategy])
    end
  end

  def test_listing_orders_note_first
    listing = [
      { name: "P.ready", note: @note },
      { name: "P.csv", size: 4096 }
    ]
    plan = ArchiveIntake::CollectionPlan.fetch_plan(listing: listing)

    assert_equal(%w[P.ready P.csv], plan.map { |row| row[:name] })
    payload = plan.find { |row| row[:name] == "P.csv" }
    assert_equal(4096, payload[:size])
    assert_match(/expected-size/, payload[:strategy])
  end

  def test_already_fetched_files_are_skipped_unless_note_arrived_later
    listing = [
      { name: "P.ready", note: @note },
      { name: "P.csv", size: nil }
    ]
    plan = ArchiveIntake::CollectionPlan.fetch_plan(
      listing: listing, already_fetched: [{ name: "P.csv" }, { name: "P.ready" }]
    )

    assert_equal([], plan)
  end

  def test_same_basename_in_different_directories_is_independent
    entries = ArchiveIntake::CollectionPlan.build(
      listing: [
        { name: "2026-12-01/P.csv", size: nil },
        { name: "2026-12-02/P.csv", size: nil }
      ],
      session: @session
    )

    assert_equal(2, entries.length)
    assert_equal(%w[2026-12-01/P.csv 2026-12-02/P.csv],
                 entries.map(&:name))
  end

  def test_multiple_notes_in_one_directory_are_ambiguous
    note_a = ArchiveIntake::HandoverNote.new(
      date: "2026-12-01", archive_id: "A-1", version: 1, sha256: "a" * 64
    )
    note_b = ArchiveIntake::HandoverNote.new(
      date: "2026-12-01", archive_id: "B-1", version: 1, sha256: "b" * 64
    )

    entries = ArchiveIntake::CollectionPlan.build(
      listing: [
        { name: "drop/P.csv", size: nil },
        { name: "drop/P.ready", note: note_a },
        { name: "drop/P.ready", note: note_b }
      ],
      session: @session
    )

    assert_equal([:ambiguous, :ambiguous], entries.map(&:action))

    chosen = ArchiveIntake::CollectionPlan.build(
      listing: [
        { name: "drop/P.csv", size: nil },
        { name: "drop/P.ready", note: note_a },
        { name: "drop/P.ready", note: note_b }
      ],
      session: @session,
      archive_id: "B-1"
    )
    payload = chosen.find(&:payload?)
    assert_equal("B-1", payload.note.archive_id)
    assert_equal(:download, payload.action)
  end

  def test_plan_reports_previously_fetched_payload_as_reusable
    @session.receive_data(path: "2026-12-01/P.csv", bytes: @bytes,
                          complete: true, declared_size: @bytes.bytesize,
                          date: "2026-12-01", archive_id: "A-1")
    note = ArchiveIntake::HandoverNote.new(
      date: "2026-12-02", archive_id: "A-1", version: 1, sha256: @digest
    )

    entries = ArchiveIntake::CollectionPlan.build(
      listing: [{ name: "2026-12-02/P.ready", note: note }],
      session: @session
    )

    entry = entries.find(&:note?)
    assert_equal(:complete, entry.data_state)
    assert_equal(:register_note, entry.action)
  end
end
