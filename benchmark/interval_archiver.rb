# frozen_string_literal: true

# Scale check for DeviceStatusArchiver: folds one day of device status
# samples (default 2_000_000 rows) split into time-ordered CSV windows,
# streaming closed intervals to /dev/null. Reports elapsed time, retained
# state and reconciliation.
#
# Usage:
#   ruby -Ilib benchmark/interval_archiver.rb [rows] [devices]

require "stringio"
require "device_status_archiver"

rows_total = (ARGV[0] || 2_000_000).to_i
device_count = (ARGV[1] || 100).to_i
window_rows = 100_000

dev_null = File.open(File::NULL, "w")
archiver = DeviceStatusArchiver.new(sink: dev_null)

GC.start
before_objects = GC.stat[:total_allocated_objects]
started = Process.clock_gettime(Process::CLOCK_MONOTONIC)

rows_left = rows_total
sequence = 0
while rows_left > 0
  count = [window_rows, rows_left].min
  window = StringIO.new
  window.puts(DeviceStatusArchiver::INPUT_HEADERS.join(","))
  count.times do
    device_index = sequence % device_count
    device_sequence = sequence / device_count
    device = "dev#{device_index}"
    time = device_sequence * 10
    status = "S#{(device_sequence / 1_000) % 4}"
    covered_from = [time - 10, 0].max
    window.puts("#{device},#{time},sample,#{status},#{covered_from}")
    sequence += 1
  end
  window.rewind
  archiver.load_window(window)
  rows_left -= count
end
archiver.flush

elapsed = Process.clock_gettime(Process::CLOCK_MONOTONIC) - started
allocated = GC.stat[:total_allocated_objects] - before_objects
stats = archiver.stats

puts("rows:                #{rows_total}")
puts("devices:             #{device_count}")
puts("elapsed:             #{format('%.2f', elapsed)} s")
puts("rows/sec:            #{format('%.0f', rows_total / elapsed)}")
puts("emitted intervals:   #{stats[:emitted_intervals]}")
puts("retained events:     #{stats[:retained_events]}")
puts("allocated objects:   #{allocated}")
puts("reconciled:          #{archiver.reconciled?}")
archiver.reconciliation.first(3).each do |report|
  puts("  #{report[:device_id]}: intervals=#{report[:intervals]} " \
       "interval=#{report[:interval_duration]} " \
       "stop=#{report[:stop_gap_duration]} " \
       "unconfirmed=#{report[:unconfirmed_gap_duration]} " \
       "span=#{report[:span_duration]}")
end
raise "reconciliation failed" unless archiver.reconciled?
