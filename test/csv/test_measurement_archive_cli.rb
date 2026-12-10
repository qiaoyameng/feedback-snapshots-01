# -*- coding: utf-8 -*-
# frozen_string_literal: false

require "json"
require "stringio"

require "csv/measurement_archive"
require "csv/measurement_archive/cli"
require_relative "helper"

class TestMeasurementArchiveCLI < Test::Unit::TestCase
  extend DifferentOFS

  def setup
    super
    @tmpdir = Dir.mktmpdir("csv-measurement-archive-cli")
    @profiles = File.join(@tmpdir, "profiles")
    @batches = File.join(@tmpdir, "batches")
    FileUtils.mkdir_p(@profiles)
    FileUtils.mkdir_p(@batches)
  end

  def teardown
    FileUtils.remove_entry(@tmpdir) if @tmpdir && File.directory?(@tmpdir)
    super
  end

  def profile(id)
    {
      "id" => id,
      "decimal_mark" => id == "station-a" ? "," : ".",
      "places" => 3,
      "columns" => {"g" => "gram"},
      "item_column" => "item",
      "remark_column" => "remark",
      "measurement_version" => "#{id}-v1",
      "output_unit" => "g",
      "write_places" => {"g" => 3},
    }
  end

  def run_cli(*arguments)
    out = StringIO.new
    err = StringIO.new
    status = CSV::MeasurementArchive::CLI.run(arguments, out: out, err: err)
    [status, out.string, err.string]
  end

  def test_help_is_available
    status, output, error = run_cli("help")
    assert_equal(0, status)
    assert_match(/Usage:/, output)
    assert_equal("", error)
  end

  def test_unknown_command_is_reported
    status, _output, error = run_cli("nope")
    assert_equal(1, status)
    assert_match(/unknown command/, error)
  end

  def test_ingest_status_and_trace_round_trip
    File.write(File.join(@profiles, "station-a.json"),
               JSON.generate(profile("station-a")))
    File.write(File.join(@batches, "a.csv"), <<~CSV)
      item,gram,remark
      X,"1,250",pending grams
    CSV

    archive_dir = File.join(@tmpdir, "archive")
    status, output, error = run_cli(
      "ingest", archive_dir,
      "--profiles", @profiles,
      "--station", "station-a",
      "--file", File.join(@batches, "a.csv"),
      "--batch", "a-batch",
    )
    assert_equal(0, status, error)
    receipt = JSON.parse(output)
    assert_equal("a-batch", receipt["batch_id"])

    status, output, error = run_cli("status", archive_dir,
                                    "--profiles", @profiles)
    assert_equal(0, status, error)
    snapshot = JSON.parse(output)
    assert_equal("1.25", snapshot["totals"]["resolved"]["grams_exact"])

    status, output, error = run_cli(
      "publish", archive_dir,
      "--profiles", @profiles,
      "--station", "station-a",
      "--batch", "return-batch",
    )
    assert_equal(0, status, error)
    publication = JSON.parse(output)
    assert_equal(1, publication["rows"])

    status, output, error = run_cli(
      "trace", archive_dir,
      "--profiles", @profiles,
      "--station", "station-a",
      "--batch", "return-batch",
    )
    assert_equal(0, status, error)
    trace = JSON.parse(output)
    assert_equal("1,250", trace["rows"].first["row"]["source_raw"])
    assert_equal("station-a-v1",
                 trace["rows"].first["row"]["measurement_version"])
  end
end
