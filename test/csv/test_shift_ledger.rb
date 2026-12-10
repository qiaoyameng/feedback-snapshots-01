# frozen_string_literal: false

require_relative "helper"
require "date"
require "json"

class TestCSVShiftLedger < Test::Unit::TestCase
  extend DifferentOFS

  NORTH_TABLE = {
    "2026-01-01" => "-05:00",
    "2026-03-08" => "-04:00",
    "2026-11-01" => "-05:00",
  }.freeze

  SOUTH_TABLE = {
    "2026-01-01" => "+08:00",
  }.freeze

  def registry
    CSV::ShiftLedger.registry(
      "north" => {
        "name" => "North Plant",
        "boundary" => "02:00",
        "timezone_table" => NORTH_TABLE,
      },
      "south" => {
        "name" => "South Plant",
        "boundary" => "02:00",
        "timezone_table" => SOUTH_TABLE,
      },
    )
  end

  def ledger(code = "north")
    registry.ledger(code)
  end

  def north
    registry.station("north")
  end

  def test_autumn_two_0130_with_offsets_share_previous_business_day
    ledger = ledger()
    ledger.add([
      {record_id: "A", registered_at: "2026-11-01 01:30 -04:00"},
      {record_id: "B", registered_at: "2026-11-01 01:30 -05:00"},
    ])

    autumn = ledger.find("north", Date.new(2026, 10, 31))
    assert_equal(%w[A B], autumn.map(&:record_id).sort)
    assert_equal(Date.new(2026, 10, 31), autumn.first.business_date)

    a = ledger.find("north", Date.new(2026, 10, 31), "A")
    b = ledger.find("north", Date.new(2026, 10, 31), "B")
    assert_equal("2026-11-01T05:30:00Z", a.utc_reported_at)
    assert_equal("2026-11-01T06:30:00Z", b.utc_reported_at)
    assert_equal("-04:00", a.reported_utc_offset)
    assert_equal("-05:00", b.reported_utc_offset)
    assert_equal(-3600, a.confirmed.utc - b.confirmed.utc)
    assert_equal("explicit-offset", a.evidence)
  end

  def test_autumn_bare_0130_keeps_two_candidates_and_blank_formal_utc
    ledger = ledger()
    ledger.add([{record_id: "C", registered_at: "2026-11-01 01:30"}])

    record = ledger.find("north", Date.new(2026, 10, 31), "C")
    assert_equal(Date.new(2026, 10, 31), record.business_date)
    assert_nil(record.utc_reported_at)
    assert_equal(["2026-11-01T05:30:00Z", "2026-11-01T06:30:00Z"],
                 record.interpretations.map(&:utc_string))
    assert_equal(%w[-04:00 -05:00],
                 record.interpretations.map(&:offset_string))
    assert_equal("candidate", record.to_row["resolution"])
    assert_equal("medium", record.to_row["confidence"])
    assert_equal("local-clock", record.evidence)
    assert_equal("2026-11-01T05:30:00Z|2026-11-01T06:30:00Z",
                 record.to_row["candidate_utc_at"])
  end

  def test_business_date_from_confirmed_source_is_not_re_derived
    ledger = ledger()
    ledger.add([
      {record_id: "D", business_date: "2026-11-01",
       registered_at: "2026-11-01 01:30"},
    ])

    record = ledger.find("north", Date.new(2026, 11, 1), "D")
    assert_equal(Date.new(2026, 11, 1), record.business_date)
    # 01:30 is before the 02:00 boundary, but the plant already recognized
    # this as the Nov 1 business day, so the confirmed date is authoritative.
    # The bare clock still has two candidates, so formal UTC stays blank.
    assert_nil(record.utc_reported_at)
    assert_equal("candidate", record.resolution)
  end

  def test_bare_local_clock_with_separate_business_date
    ledger = ledger()
    ledger.add([{record_id: "BD", local_time: "01:30",
                 business_date: "2026-11-01"}])

    record = ledger.find("north", Date.new(2026, 11, 1), "BD")
    assert_equal(Date.new(2026, 11, 1), record.business_date)
    assert_equal("01:30", record.local_time)
    assert_nil(record.utc_reported_at)
    assert_equal(2, record.interpretations.length)
  end

  def test_spring_skipped_0230_is_nonexistent
    ledger = ledger()
    ledger.add([{record_id: "E", registered_at: "2026-03-08 02:30"}])

    record = ledger.find("north", Date.new(2026, 3, 8), "E")
    assert_equal("nonexistent-local-time", record.resolution)
    assert_nil(record.utc_reported_at)
    assert_equal([], record.interpretations)
    assert_equal("none", record.to_row["confidence"])
  end

  def test_date_only_source_keeps_business_date_and_blanks_time_and_offset
    ledger = ledger()
    ledger.add([{record_id: "F", business_date: "2026-11-02"}])

    record = ledger.find("north", Date.new(2026, 11, 2), "F")
    assert_equal(Date.new(2026, 11, 2), record.business_date)
    assert_equal("business-date-only", record.evidence)
    assert_equal("date-only", record.resolution)
    assert_nil(record.utc_reported_at)
    assert_nil(record.to_row["local_time"])
    assert_equal("2026-11-02T07:00:00Z", record.utc_start)
    assert_equal("2026-11-03T07:00:00Z", record.utc_end)
  end

  def test_second_station_date_only
    ledger = ledger("south")
    ledger.add([{record_id: "S-1", business_date: "2026-11-02"}])

    record = ledger.find("south", Date.new(2026, 11, 2), "S-1")
    assert_equal("business-date-only", record.evidence)
    assert_nil(record.utc_reported_at)
    assert_nil(record.to_row["local_time"])
    assert_equal("2026-11-01T18:00:00Z", record.utc_start)
  end

  def test_source_precision_is_preserved
    ledger = ledger()
    ledger.add([
      {record_id: "P-1", registered_at: "2026-11-02 09:15"},
      {record_id: "P-2", registered_at: "2026-11-02 09:15:07.250"},
    ])

    minute = ledger.find("north", Date.new(2026, 11, 2), "P-1")
    precise = ledger.find("north", Date.new(2026, 11, 2), "P-2")
    assert_equal("09:15", minute.to_row["local_time"])
    assert_equal("2026-11-02T14:15:00Z", minute.utc_reported_at)
    assert_equal("09:15:07.250", precise.to_row["local_time"])
    assert_equal("2026-11-02T14:15:07.250Z", precise.utc_reported_at)
  end

  def test_utc_sorted_output_is_reopenable_and_rows_keep_origin
    require "tempfile"
    output = Tempfile.new(["shift-ledger", ".csv"])
    begin
      ledger = ledger()
      ledger.add([
        {record_id: "B", registered_at: "2026-11-01 01:30 -05:00"},
        {record_id: "A", registered_at: "2026-11-01 01:30 -04:00"},
        {record_id: "Z", registered_at: "2026-10-31 12:00"},
      ])
      CSV::ShiftLedger::Writer.write_current_utc_sorted(output.path, ledger)

      reopened = CSV.read(output.path, headers: true)
      utc_values = reopened.map { |row| row["utc_reported_at"] }
      assert_equal(utc_values.sort, utc_values)

      row = reopened.find { |candidate| candidate["legacy_record_id"] == "B" }
      assert_equal("2026-11-01T06:30:00Z", row["utc_reported_at"])
      assert_equal("-05:00", row["utc_offset"])
      assert_equal("north", row["station"])
      assert_equal("2026-10-31", row["business_date"])
      assert_equal("01:30", row["local_time"])
    ensure
      output.close(true)
    end
  end

  def test_history_keeps_candidates_after_confirmation
    ledger = ledger()
    ledger.add([{record_id: "C", registered_at: "2026-11-01 01:30",
                 legacy_shift: "night"}],
               revision_id: "r1",
               received_at: "2026-11-02T00:00:00Z")
    ledger.revise(CSV::ShiftLedger.correction(
                    revision_id: "r2",
                    station: registry.station("north"),
                    record_id: "C",
                    confirmed_utc_at: "2026-11-01T05:30:00Z",
                    received_at: "2026-11-08T12:00:00Z",
                  ))

    original = ledger.history_for("north", Date.new(2026, 10, 31), "C")
    assert_equal(2, original.length)
    first, second = original.sort_by { |row| row.version.sequence }
    assert_equal(%w[2026-11-01T05:30:00Z 2026-11-01T06:30:00Z],
                 first.record.interpretations.map(&:utc_string))
    assert_nil(first.record.utc_reported_at)
    assert_equal("night", first.record.legacy_shift)
    assert_equal("2026-11-01T05:30:00Z", second.record.utc_reported_at)
    assert_equal(2, second.record.interpretations.length)
    assert_equal("confirmed-candidate", second.record.evidence)
  end

  def test_same_utc_value_stays_in_its_own_business_day_report
    ledger = ledger()
    ledger.add([
      # Same UTC instant (06:30Z) but different local dates:
      # 01:30-05:00 is before the 02:00 boundary -> Oct 31.
      # 02:30-04:00 is after the boundary        -> Nov 1.
      {record_id: "EARLY", registered_at: "2026-11-01 01:30 -05:00"},
      {record_id: "LATE", registered_at: "2026-11-01 02:30 -04:00"},
    ])

    early = ledger.find("north", Date.new(2026, 10, 31), "EARLY")
    late = ledger.find("north", Date.new(2026, 11, 1), "LATE")
    assert_equal("2026-11-01T06:30:00Z", early.utc_reported_at)
    assert_equal("2026-11-01T06:30:00Z", late.utc_reported_at)
    assert_equal(Date.new(2026, 10, 31), early.business_date)
    assert_equal(Date.new(2026, 11, 1), late.business_date)

    Dir.mktmpdir do |directory|
      CSV::ShiftLedger::Writer.write_daily(directory, ledger)
      october = CSV.read(File.join(directory, "2026-10-31.csv"), headers: true)
      november = CSV.read(File.join(directory, "2026-11-01.csv"), headers: true)
      assert_equal(["EARLY"], october.map { |row| row["legacy_record_id"] })
      assert_equal(["LATE"], november.map { |row| row["legacy_record_id"] })
    end
  end

  def test_business_date_scoped_correction_leaves_other_day_alone
    ledger = ledger()
    ledger.add([
      {record_id: "EARLY", registered_at: "2026-11-01 01:30 -05:00"},
      {record_id: "LATE", registered_at: "2026-11-01 02:30 -04:00"},
    ])

    correction = CSV::ShiftLedger.correction(
      revision_id: "r2",
      station: north,
      business_date: "2026-10-31",
      new_business_date: "2026-11-01",
      received_at: "2026-11-05T07:00:00Z",
    )
    version = ledger.revise(correction)

    assert_equal(%w[EARLY], version.records.map(&:record_id))
    late = ledger.find("north", Date.new(2026, 11, 1), "LATE")
    assert_equal("2026-11-01T06:30:00Z", late.utc_reported_at)
    assert_equal(2, ledger.find("north", Date.new(2026, 11, 1)).length)

    manifest = ledger.patch_manifest(version)
    assert_equal(1, manifest.length)
    assert_equal("north", manifest.first["station"])
    assert_equal(["2026-10-31"], manifest.first["dates"].map { |date| date["business_date"] })
    assert_equal(["2026-10-31"], manifest.first["addressed_dates"])
    assert_equal(["2026-11-01"],
                 manifest.first["dates"].first["result_business_dates"])
  end

  def test_two_plants_same_week_corrections_are_routed_and_scoped
    registry = registry()
    set = registry.ledger_set
    set.add("north", [{record_id: "N-A", registered_at: "2026-11-01 01:30",
                       legacy_shift: "night"}],
            revision_id: "r1", received_at: "2026-11-02T02:30:00Z")
    set.add("south", [{record_id: "S-A", registered_at: "2026-11-03 01:20",
                       legacy_shift: "day"}],
            revision_id: "r1", received_at: "2026-11-03T18:30:00Z")

    north_correction = CSV::ShiftLedger.correction(
      revision_id: "r2",
      station: registry.station("north"),
      record_id: "N-A",
      confirmed_utc_at: "2026-11-01T05:30:00Z",
      received_at: "2026-11-06T07:15:00Z",
    )
    south_correction = CSV::ShiftLedger.correction(
      revision_id: "r2s",
      station: registry.station("south"),
      record_id: "S-A",
      corrects_business_date: true,
      old_business_date: "2026-11-02",
      new_business_date: "2026-11-03",
      received_at: "2026-11-07T18:15:00Z",
    )

    north_version = set.revise(north_correction)
    south_version = set.revise(south_correction)

    assert_equal(1, set.patch_manifest(north_version).length)
    assert_equal(1, set.patch_manifest(south_version).length)

    north_manifest = set.patch_manifest(north_version)
    assert_equal("north", north_manifest.first["station"])
    assert_equal(["2026-10-31"], north_manifest.first["dates"].map { |d| d["business_date"] })
    assert_equal(["2026-10-31"], north_manifest.first["addressed_dates"])
    assert_equal(["2026-10-31T06:00:00Z"], north_manifest.first["dates"].map { |d| d["utc_start"] })

    north = set.find("north", Date.new(2026, 10, 31), "N-A")
    original_north = set.history_for("north", Date.new(2026, 10, 31), "N-A")
    assert_equal(2, original_north.length)
    assert_equal("night", original_north.first.record.legacy_shift)
    assert_equal("2026-11-01T05:30:00Z", north.utc_reported_at)
    assert_equal("2026-11-01T06:30:00Z", original_north.first.record.interpretations.last.utc_string)

    south = set.find("south", Date.new(2026, 11, 3), "S-A")
    assert_equal(Date.new(2026, 11, 3), south.business_date)
    assert_equal(1, set.history_for("south", Date.new(2026, 11, 2), "S-A").length)
  end

  def test_new_conversion_table_keeps_original_offset_and_utc
    ledger = ledger()
    ledger.add([{record_id: "U-1",
                 registered_at: "2026-11-01 01:30",
                 utc_offset: "-04:00",
                 utc_reported_at: "2026-11-01T05:30:00Z",
                 business_date: "2026-10-31"}])

    record = ledger.find("north", Date.new(2026, 10, 31), "U-1")
    assert_equal("2026-11-01T05:30:00Z", record.utc_reported_at)
    assert_equal("-04:00", record.reported_utc_offset)
    assert_equal("explicit-offset", record.evidence)
    assert_equal("resolved", record.resolution)
  end

  def test_legacy_csv_reader_maps_aliases
    require "tempfile"
    file = Tempfile.new(["legacy", ".csv"])
    begin
      file.write("编号,登记时刻,班次\n 1 ,2026-11-01 01:30 -04:00,night\n")
      file.close
      records = CSV::ShiftLedger.read_legacy(file.path,
                                            station: registry.station("north"))
      assert_equal(1, records.length)
      assert_equal(" 1 ", records.first.record_id)
      assert_equal(-14_400, records.first.utc_offset)
    ensure
      file.close(true)
    end
  end
end
