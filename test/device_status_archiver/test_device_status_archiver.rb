# frozen_string_literal: true

require "csv"
require "device_status_archiver"

begin
  require "test/unit"
rescue LoadError
  require_relative "../lib/mini_test_unit"
end

class TestDeviceStatusArchiver < Test::Unit::TestCase
  def window(*rows)
    CSV.generate do |csv|
      csv << DeviceStatusArchiver::INPUT_HEADERS
      rows.each { |row| csv << row }
    end
  end

  def sample(device, time, status, covered_from)
    [device, time, "sample", status, covered_from]
  end

  def stop(device, time)
    [device, time, "stop", nil, nil]
  end

  def intervals(archiver)
    archiver.preview.map(&:to_h)
  end

  # A status continuing across two time-ordered windows archives as one
  # interval.
  def test_continuation_across_windows_is_one_interval
    archiver = DeviceStatusArchiver.new
    archiver.load_window(window(
      sample("d1", 10, "A", 10),
      sample("d1", 20, "A", 10),
      sample("d1", 30, "A", 20)
    ))
    archiver.load_window(window(
      sample("d1", 40, "A", 30),
      sample("d1", 50, "A", 40)
    ))
    archiver.flush

    assert_equal(1, archiver.preview.size)
    interval = archiver.preview.first
    assert_equal(["d1", "A", 10, 50, 5],
                 [interval.device_id, interval.status, interval.start,
                  interval.end, interval.sample_count])
    assert_equal(40, interval.duration)
    assert do
      archiver.reconciled?
    end
  end

  # Without coverage confirmation between two samples a gap is archived,
  # even for equal status values.
  def test_unconfirmed_coverage_shows_gap
    archiver = DeviceStatusArchiver.new
    archiver.load_window(window(
      sample("d1", 10, "A", 10),
      sample("d1", 50, "A", 50)
    ))
    archiver.flush

    assert_equal([[10, 10], [50, 50]],
                 archiver.preview.map { |i| [i.start, i.end] })
    report = archiver.reconciliation.first
    assert_equal(40, report[:unconfirmed_gap_duration])
    assert_equal(0, report[:stop_gap_duration])
    assert do
      archiver.reconciled?
    end
  end

  # A stop-sampling notice breaks continuity: the same status value on both
  # sides of the stop period still shows a gap.
  def test_stop_sampling_breaks_continuity
    archiver = DeviceStatusArchiver.new
    archiver.load_window(window(
      sample("d1", 10, "A", 10),
      sample("d1", 20, "A", 10),
      stop("d1", 30),
      sample("d1", 40, "A", 40),
      sample("d1", 50, "A", 40)
    ))
    archiver.flush

    assert_equal([[10, 30], [40, 50]],
                 archiver.preview.map { |i| [i.start, i.end] })
    report = archiver.reconciliation.first
    assert_equal(10, report[:stop_gap_duration])
    assert_equal(30, report[:interval_duration])
    assert do
      archiver.reconciled?
    end
  end

  # Coverage claims that would cross a stop are not honored.
  def test_coverage_cannot_cross_stop
    archiver = DeviceStatusArchiver.new
    archiver.load_window(window(
      sample("d1", 10, "A", 10),
      stop("d1", 30),
      sample("d1", 50, "A", 20)
    ))
    archiver.flush

    assert_equal([[10, 30], [50, 50]],
                 archiver.preview.map { |i| [i.start, i.end] })
    report = archiver.reconciliation.first
    assert_equal(20, report[:stop_gap_duration])
    assert do
      archiver.reconciled?
    end
  end

  # The last record of a window re-sent in the next window is de-duplicated,
  # and a late stop notice revises only the still-open tail segment: closed
  # earlier segments stay untouched.
  def test_resent_record_and_late_stop_revise_only_open_tail
    archiver = DeviceStatusArchiver.new
    archiver.load_window(window(
      sample("d1", 0, "B", 0),
      sample("d1", 5, "B", 0),
      sample("d1", 10, "A", 5),
      sample("d1", 20, "A", 10),
      sample("d1", 30, "A", 20),
      sample("d1", 40, "A", 30),
      sample("d1", 50, "A", 40)
    ))
    first_preview = intervals(archiver)
    assert_equal([["B", 0, 5], ["A", 5, 50]],
                 first_preview.map { |i| [i[:status], i[:start], i[:end]] })

    archiver.load_window(window(
      sample("d1", 50, "A", 40), # re-sent last record of previous window
      stop("d1", 35),            # late stop-sampling notice
      sample("d1", 60, "A", 50)
    ))
    second_preview = intervals(archiver)
    assert_equal([["B", 0, 5], ["A", 5, 35], ["A", 40, 60]],
                 second_preview.map { |i| [i[:status], i[:start], i[:end]] })

    assert_equal(first_preview.first, second_preview.first,
                 "closed early segment must be unaffected")
    assert_not_equal(first_preview.last, second_preview.last,
                     "open tail segment must be revised")
    assert_equal(1, archiver.stats[:duplicates])
    assert_equal(0, archiver.stats[:rejected_late])
    archiver.flush
    assert do
      archiver.reconciled?
    end
  end

  # Events older than the sealed frontier are rejected, not applied.
  def test_event_older_than_sealed_frontier_is_rejected
    archiver = DeviceStatusArchiver.new
    archiver.load_window(window(
      sample("d1", 10, "A", 10),
      sample("d1", 20, "B", 10),
      stop("d1", 30)
    ))
    archiver.load_window(window(stop("d1", 25)))
    assert_equal(1, archiver.stats[:rejected_late])
    archiver.flush
    assert_equal([[10, 10], [10, 30]],
                 archiver.preview.map { |i| [i.start, i.end] })
    assert do
      archiver.reconciled?
    end
  end

  # Moving the window split position does not change the final archive.
  def test_window_split_position_does_not_change_result
    rows = [
      sample("d1", 0, "B", 0),
      sample("d1", 5, "B", 0),
      sample("d1", 10, "A", 5),
      sample("d1", 20, "A", 10),
      sample("d2", 3, "X", 3),
      sample("d2", 9, "X", 3),
      sample("d1", 30, "A", 20),
      stop("d1", 35),
      sample("d1", 40, "A", 40),
      sample("d1", 50, "A", 40),
      sample("d2", 21, "Y", 9),
      sample("d1", 60, "A", 50),
    ]

    reference = run_with_windows([rows])
    assert_equal(reference, run_with_windows([rows[0, 4], rows[4, 5], rows[9..]]))
    assert_equal(reference, run_with_windows(rows.map { |row| [row] }))
    assert_equal(reference, run_with_windows([rows[0, 7], rows[7..]]))
  end

  # Stopping and restarting at an open interval (snapshot/restore) yields
  # the same final archive as an uninterrupted run.
  def test_checkpoint_restart_at_open_interval
    windows = [
      [sample("d1", 0, "A", 0), sample("d1", 10, "A", 0)],
      [sample("d1", 20, "A", 10), sample("d1", 30, "A", 20)],
      [stop("d1", 35), sample("d1", 40, "A", 40), sample("d1", 50, "A", 40)],
    ]

    uninterrupted = DeviceStatusArchiver.new
    windows.each { |rows| uninterrupted.load_window(window(*rows)) }
    uninterrupted.flush

    restarted = DeviceStatusArchiver.new
    restarted.load_window(window(*windows[0]))
    snapshot = nil
    2.times { snapshot = restarted.snapshot } # idempotent
    restored = DeviceStatusArchiver.restore(Marshal.load(Marshal.dump(snapshot)))
    windows[1..].each { |rows| restored.load_window(window(*rows)) }
    restored.flush

    assert_equal(intervals(uninterrupted), intervals(restored))
    assert_equal(uninterrupted.reconciliation, restored.reconciliation)
    assert do
      restored.reconciled?
    end
  end

  # Closed segments stream out continuously; retained memory does not grow
  # with the number of closed segments.
  def test_closed_segments_stream_out_with_bounded_memory
    emitted = []
    archiver = DeviceStatusArchiver.new(sink: ->(interval) { emitted << interval })
    100_000.times do |i|
      archiver << ["d1", i * 10, "sample", "S#{i / 1000}", [i * 10 - 10, 0].max]
    end
    archiver.flush

    assert_equal(100, emitted.size)
    assert_equal(1, archiver.stats[:devices])
    assert_operator(archiver.stats[:retained_events], :<=, 1001,
                    "only the open tail may be retained")
    assert_equal(999_990, emitted.sum(&:duration))
    assert do
      archiver.reconciled?
    end
  end

  # Emitted intervals can be written as CSV to an IO sink.
  def test_io_sink_receives_csv_rows
    require "stringio"
    io = StringIO.new
    archiver = DeviceStatusArchiver.new(sink: io)
    archiver.load_window(window(
      sample("d1", 10, "A", 10),
      sample("d1", 20, "A", 10),
      stop("d1", 25)
    ))
    archiver.flush
    io.rewind
    rows = CSV(io, headers: true).read
    assert_equal(1, rows.size)
    assert_equal(["d1", "A", "10", "25", "15", "2"],
                 [rows[0]["device_id"], rows[0]["status"], rows[0]["start"],
                  rows[0]["end"], rows[0]["duration"], rows[0]["sample_count"]])
  end

  def test_iso8601_timestamps
    archiver = DeviceStatusArchiver.new
    archiver.load_window(window(
      ["d1", "2026-12-11T00:00:00Z", "sample", "A", "2026-12-11T00:00:00Z"],
      ["d1", "2026-12-11T00:01:00Z", "sample", "A", "2026-12-11T00:00:00Z"]
    ))
    archiver.flush
    assert_equal(60.0, archiver.preview.first.duration)
    assert do
      archiver.reconciled?
    end
  end

  private

  def run_with_windows(windows)
    archiver = DeviceStatusArchiver.new
    windows.each { |rows| archiver.load_window(window(*rows)) }
    archiver.flush
    intervals(archiver)
  end
end
