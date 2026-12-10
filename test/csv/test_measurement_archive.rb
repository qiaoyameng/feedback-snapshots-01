# -*- coding: utf-8 -*-
# frozen_string_literal: false

require "csv/measurement_archive"
require_relative "helper"

class TestMeasurementArchive < Test::Unit::TestCase
  extend DifferentOFS

  def setup
    super
    @tmpdir = Dir.mktmpdir("csv-measurement-archive")
  end

  def teardown
    FileUtils.remove_entry(@tmpdir) if @tmpdir && File.directory?(@tmpdir)
    super
  end

  def station_a(overrides = {})
    {
      "id" => "A",
      "name" => "Station A",
      "decimal_mark" => ",",
      "places" => 3,
      "columns" => {"kg" => "kg", "g" => "g"},
      "item_column" => "item",
      "remark_column" => "remark",
      "measurement_version" => "A-2026-01",
      "output_unit" => "kg",
      "write_places" => {"kg" => 3},
    }.merge(overrides)
  end

  def station_b(overrides = {})
    {
      "id" => "B",
      "name" => "Station B",
      "decimal_mark" => ".",
      "places" => 3,
      "columns" => {"g" => "gram"},
      "item_column" => "item",
      "remark_column" => "remark",
      "measurement_version" => "B-2026-01",
      "output_unit" => "g",
      "write_places" => {"g" => 3},
    }.merge(overrides)
  end

  def build_archive(profiles = {"A" => station_a, "B" => station_b})
    CSV::MeasurementArchive.new(
      CSV::MeasurementArchive::Store.new(File.join(@tmpdir, "archive")),
      profiles,
    )
  end

  def write(name, content)
    path = File.join(@tmpdir, name)
    File.write(path, content)
    path
  end

  def test_same_measurement_in_kg_and_g_resolves
    path = write("a.csv", <<~CSV)
      item,kg,g,remark
      X,"1,250",1250,same measurement
    CSV
    archive = build_archive
    archive.ingest(path, "A")

    snapshot = archive.snapshot
    assert_equal(["resolved"], snapshot["groups"].map { |group| group["status"] })
    assert_equal("1250", snapshot["totals"]["resolved"]["grams_exact"])
    assert_equal(1, snapshot["totals"]["resolved"]["count"])
  end

  def test_same_item_but_conflicting_confirmed_readings_keeps_both
    path = write("a.csv", <<~CSV)
      item,kg,g,remark
      X,,1250,"first confirmed reading"
      X,,"1250,001","second confirmed reading"
    CSV
    archive = build_archive
    archive.ingest(path, "A")

    group = archive.snapshot["groups"].first
    assert_equal("conflict", group["status"])
    measurement_groups = group["evidence"].find do |entry|
      entry["role"] == "conflict"
    end["measurement_groups"]
    assert_equal(["1250", "1250.001"],
                 measurement_groups.map { |values| values.first["exact"] }.sort)
    assert_equal(2, measurement_groups.size)
  end

  def test_missing_value_is_not_zero
    path = write("a.csv", <<~CSV)
      item,kg,g,remark
      X,0,,not measured in grams
      Y,,0,measured as zero grams
      Z,,,not measured at all
    CSV
    archive = build_archive
    archive.ingest(path, "A")

    x = archive.snapshot["groups"].find { |group| group["item"] == "X" }
    y = archive.snapshot["groups"].find { |group| group["item"] == "Y" }
    z = archive.snapshot["groups"].find { |group| group["item"] == "Z" }
    assert_equal("resolved", x["status"])
    assert_equal("resolved", y["status"])
    assert_equal("missing", z["status"])
    assert_equal("0", y["grams"]["exact"])
    assert_equal(["kg"], x["evidence"].map { |entry| entry["unit"] })
    assert_equal(["g"], y["evidence"].map { |entry| entry["unit"] })
    assert_equal(["kg", "g"], z["evidence"].map { |entry| entry["unit"] })
    assert_equal([nil, nil], z["evidence"].map { |entry| entry["grams"] })
  end

  def test_station_b_decimal_dot_is_grams_not_kilograms
    path = write("b.csv", <<~CSV)
      item,gram,remark
      Y,1.250,originally grams
    CSV
    archive = build_archive
    archive.ingest(path, "B")

    group = archive.snapshot["groups"].first
    assert_equal("resolved", group["status"])
    assert_equal("1.25", group["grams"]["exact"])
    assert_equal("gram", group["evidence"].first["source"]["column"])
    assert_equal("g", group["evidence"].first["unit"])
  end

  def test_same_lexical_value_from_two_stations_is_not_automatically_equal
    a = write("a.csv", <<~CSV)
      item,kg,g,remark
      X,"1,250",1250,
    CSV
    b = write("b.csv", <<~CSV)
      item,gram,remark
      X,1.250,
    CSV
    archive = build_archive
    archive.ingest(a, "A")
    archive.ingest(b, "B")

    group = archive.snapshot["groups"].first
    assert_equal("conflict", group["status"])
    exact = group["evidence"].find { |entry| entry["role"] == "conflict" }
    assert_equal(["1.25", "1250"],
                 exact["measurement_groups"].map { |values| values.first["exact"] }.sort)
  end

  def test_pending_station_keeps_values_and_other_station_can_publish
    pending_a = write("a.csv", <<~CSV)
      item,kg,g,remark
      X,"1,250",1250,pending configuration
    CSV
    ready_b = write("b.csv", <<~CSV)
      item,gram,remark
      Y,250,
    CSV

    archive = build_archive(
      "A" => station_a("approved" => false),
      "B" => station_b,
    )
    archive.ingest(pending_a, "A")
    archive.ingest(ready_b, "B")

    snapshot = archive.snapshot
    assert_equal(["pending", "resolved"],
                 snapshot["groups"].map { |group| group["status"] })
    pending = snapshot["groups"].first
    assert_equal("1,250", pending["evidence"].first["raw"])
    assert_equal("kg", pending["evidence"].first["unit"])
    assert_equal("A-2026-01", pending["evidence"].first["source"]["measurement_version"])

    publication = archive.publish_to("B")
    assert_equal(["Y"], publication["rows"].map { |row| row["item"] })
    assert_equal("250.000", publication["rows"].first["returned_value"])
    assert_equal(["X"],
                 publication["excluded"].map { |entry| entry["item"] })
    assert_equal("pending", publication["excluded"].first["status"])
  end

  def test_reingest_same_batch_does_not_change_first_archive
    path = write("a.csv", <<~CSV)
      item,kg,g,remark
      X,"1,250",1250,
    CSV
    archive = build_archive
    first = archive.ingest(path, "A")
    digest = archive.snapshot["state_digest"]
    count = archive.store.events.size

    second = archive.ingest(path, "A")
    assert_equal(first["receipt_key"], second["receipt_key"])
    assert_equal(count, archive.store.events.size)
    assert_equal(digest, archive.snapshot["state_digest"])
  end

  def test_new_profile_version_adds_evidence_but_preserves_first_record
    path = write("a.csv", <<~CSV)
      item,kg,g,remark
      X,"1,250",1250,
    CSV
    archive = build_archive
    archive.ingest(path, "A", batch_id: "A-batch-1")
    before = archive.snapshot

    archive_v2 = build_archive(
      "A" => station_a("measurement_version" => "A-2026-02"),
      "B" => station_b,
    )
    archive_v2.ingest(path, "A", batch_id: "A-batch-1")
    after = archive_v2.snapshot

    first = before["groups"].first["evidence"].first
    later = after["groups"].first["evidence"]
    assert_true(later.any? { |entry| entry["source"]["measurement_version"] == "A-2026-02" })
    first_after = later.min_by { |entry| entry["ordinal"] }
    assert_equal(first["record_id"], first_after["record_id"])
    assert_true(first_after["first_archived"])
    assert_equal(first["raw"], first_after["raw"])
    assert_equal("1250", after["totals"]["resolved"]["grams_exact"])
  end

  def test_approved_version_clears_pending_without_moving_first_record
    path = write("a.csv", <<~CSV)
      item,kg,g,remark
      X,"1,250",1250,"same note
      wrapping line"
    CSV
    archive = build_archive(
      "A" => station_a("measurement_version" => "A-2026-00",
                       "approved" => false),
      "B" => station_b,
    )
    archive.ingest(path, "A", batch_id: "A-batch-1")
    before = archive.snapshot
    assert_equal("pending", before["groups"].first["status"])

    approved = build_archive(
      "A" => station_a("measurement_version" => "A-2026-01"),
      "B" => station_b,
    )
    approved.ingest(path, "A", batch_id: "A-batch-1")
    after = approved.snapshot

    assert_equal("resolved", after["groups"].first["status"])
    first_before = before["groups"].first["evidence"].first
    first_after = after["groups"].first["evidence"].min_by { |entry| entry["ordinal"] }
    assert_equal(first_before["record_id"], first_after["record_id"])
    assert_equal("1,250", first_after["raw"])
    assert_equal("kg", first_after["unit"])
    assert_equal("A-2026-00", first_after["source"]["measurement_version"])
    assert_equal("same note\nwrapping line", first_after["remark"])
    assert_true(first_after["first_archived"])
  end

  def test_republishing_same_batch_returns_original_publication
    path = write("a.csv", <<~CSV)
      item,kg,g,remark
      X,"1,250",1250,
    CSV
    archive = build_archive
    archive.ingest(path, "A")
    first = archive.publish_to("B", batch_id: "return-1")

    again = archive.publish_to("B", batch_id: "return-1")
    assert_equal(first["published_at"], again["published_at"])
    assert_equal(first["rows"], again["rows"])
    assert_equal(1, archive.publications.size)
  end

  def test_return_csv_uses_destination_columns_and_reopens_exactly
    path = write("a.csv", <<~CSV)
      item,kg,g,remark
      X,"1,250",1250,
    CSV
    archive = build_archive
    archive.ingest(path, "A")
    archive.publish_to("B", batch_id: "return-1")

    csv_path = archive.store.csv_export_path("publication-B-return-1")
    rows = CSV.read(csv_path, headers: true)
    assert_equal(["item", "gram", "exact_grams", "measurement_version",
                  "source_station", "source_batch_id", "source_raw",
                  "source_unit", "sources"], rows.headers)
    row = rows.first
    assert_equal("1250.000", row["gram"])
    assert_equal(1250, JSON.parse(row["exact_grams"]).first)
    assert_equal("1,250", row["source_raw"])
    assert_equal("kg", row["source_unit"])
    assert_equal("A-2026-01", row["measurement_version"])
    assert_equal(2, JSON.parse(row["sources"]).size)
  end

  def test_return_to_legacy_station_uses_its_declared_precision
    high_precision = {
      "id" => "H",
      "decimal_mark" => ".",
      "places" => 6,
      "columns" => {"g" => "gram"},
      "item_column" => "item",
      "remark_column" => "remark",
      "measurement_version" => "H-1",
      "output_unit" => "g",
      "write_places" => {"g" => 6},
    }
    a = write("a.csv", <<~CSV)
      item,kg,g,remark
      X,"1,250",1250,
    CSV
    h = write("h.csv", <<~CSV)
      item,gram,remark
      Y,250.0005,
    CSV
    archive = build_archive(
      "A" => station_a,
      "B" => station_b,
      "H" => high_precision,
    )
    archive.ingest(a, "A")
    archive.ingest(h, "H")

    publication = archive.publish_to("B")
    assert_equal(["X"], publication["rows"].map { |row| row["item"] })
    assert_equal(["Y"], publication["excluded"].map { |row| row["item"] })
    assert_equal("not_representable_at_station_precision",
                 publication["excluded"].first["reason"])
  end

  def test_publication_is_traceable_back_to_original_field_and_version
    path = write("a.csv", <<~CSV)
      item,kg,g,remark
      X,"1,250",1250,
    CSV
    archive = build_archive
    archive.ingest(path, "A")
    publication = archive.publish_to("B")
    row = publication["rows"].first

    trace = archive.trace_publication("B", batch_id: publication["batch_id"])
    assert_equal(1250, row["exact_grams"][0])
    assert_equal("1250.000", trace["rows"].first["row"]["returned_value"])
    assert_equal("1,250", trace["rows"].first["row"]["source_raw"])
    assert_equal("kg", trace["rows"].first["row"]["source_unit"])
    assert_equal("A-2026-01", trace["rows"].first["row"]["measurement_version"])
  end

  def test_reopen_recomputes_totals_and_detects_stale_output
    a = write("a.csv", <<~CSV)
      item,kg,g,remark
      X,"1,250",1250,
    CSV
    b = write("b.csv", <<~CSV)
      item,gram,remark
      Y,250,
    CSV
    archive = build_archive
    archive.ingest(a, "A")
    archive.ingest(b, "B")

    reopen = archive.reopen
    assert_true(reopen["ok"])
    assert_equal("1500", reopen["totals"]["resolved"]["grams_exact"])
  end

  def test_multiline_remark_preserves_line_range_and_text
    path = write("a.csv", <<~CSV)
      item,kg,g,remark
      X,"1,250",1250,"first line
      second line"
    CSV
    archive = build_archive
    archive.ingest(path, "A")

    evidence = archive.snapshot["groups"].first["evidence"].first
    assert_equal("first line\nsecond line", evidence["remark"])
    assert_equal(2, evidence["source"]["line_start"])
    assert_equal(3, evidence["source"]["line_end"])
  end

  def test_impact_reports_affected_items_and_totals
    a = write("a.csv", <<~CSV)
      item,kg,g,remark
      X,"1,250",1250,
    CSV
    archive = build_archive
    archive.ingest(a, "A", batch_id: "batch-x")
    batch_id = archive.receipts.first["batch_id"]

    impact = archive.impact(batch_id)
    assert_equal(["X"], impact["items"])
    assert_equal(2, impact["readings"].size)
    assert_equal("1250", impact["totals"]["resolved"]["grams_exact"])
  end
end
