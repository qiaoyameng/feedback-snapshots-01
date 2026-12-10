# frozen_string_literal: true

require "csv"
require "set"
require "time"

# DeviceStatusArchiver folds time-ordered CSV "windows" of device status
# samples into archived status intervals.
#
# Input rows (CSV with headers):
#   device_id,time,kind,status,covered_from
#
# * +device_id+     - device identifier (String)
# * +time+          - event time (epoch seconds or ISO8601)
# * +kind+          - "sample" (status sample) or "stop" (stop-sampling notice)
# * +status+        - status value for samples
# * +covered_from+  - coverage confirmation: the sample confirms the status
#                     back to this time. Two consecutive samples are only
#                     treated as continuous when the later sample's
#                     +covered_from+ reaches back to (or before) the previous
#                     sample's time. Without confirmation a gap is archived.
#
# Semantics:
# * A status continuing across window boundaries archives as ONE interval.
# * A stop-sampling notice breaks continuity: even if the same status value
#   is seen right before and right after the stop period, a gap is archived.
#   The open interval is closed at the stop time; coverage claims that would
#   cross a stop are not honored.
# * Re-sent records (e.g. the last record of the previous window repeated in
#   the next window) are de-duplicated.
# * Late events (e.g. a stop notice arriving in a later window) revise only
#   the still-open tail segment of a device; already closed segments are
#   never touched. Events older than the sealed frontier are rejected and
#   counted in stats[:rejected_late].
# * Closed segments are emitted to the sink as soon as they close, so memory
#   stays bounded by the open tail per device, not by the archived history.
# * +snapshot+/+restore+ allow stopping and restarting mid-stream (even at an
#   open interval); the final archive is identical regardless of where
#   window boundaries are placed.
# * +reconciliation+ balances archived interval durations plus declared stop
#   gaps plus unconfirmed gaps against the source record span per device.
class DeviceStatusArchiver
  KIND_SAMPLE = "sample"
  KIND_STOP = "stop"
  KINDS = [KIND_SAMPLE, KIND_STOP].freeze

  INPUT_HEADERS = %w[device_id time kind status covered_from].freeze
  INTERVAL_HEADERS = %w[device_id status start end duration sample_count].freeze

  # A closed (or currently open, in previews) status interval.
  Interval = Struct.new(:device_id, :status, :start, :end, :sample_count,
                        keyword_init: true) do
    def duration
      self.end - start
    end

    def to_row
      [device_id, status, start, self.end, duration, sample_count]
    end

    def to_h
      {
        device_id: device_id,
        status: status,
        start: start,
        end: self.end,
        duration: duration,
        sample_count: sample_count,
      }
    end
  end

  Event = Struct.new(:time, :kind, :status, :covered_from)

  # Per-device folding state. Only the open tail (events of the currently
  # open segment) is retained; closed segments are emitted and forgotten.
  class DeviceState
    attr_accessor :device_id, :cursor, :recon_start,
                  :first_event_time, :last_event_time,
                  :last_stop_time, :open, :tail, :tail_keys, :tail_base,
                  :last_key, :interval_duration, :stop_gap_duration,
                  :unconfirmed_gap_duration, :intervals_emitted

    def initialize(device_id)
      @device_id = device_id
      @cursor = nil
      @recon_start = nil
      @first_event_time = nil
      @last_event_time = nil
      @last_stop_time = nil
      @open = nil
      @tail = []
      @tail_keys = Set.new
      @tail_base = nil
      @last_key = nil
      @interval_duration = 0
      @stop_gap_duration = 0
      @unconfirmed_gap_duration = 0
      @intervals_emitted = 0
    end

    def note_bounds(time)
      @first_event_time = time if @first_event_time.nil? || time < @first_event_time
      @last_event_time = time if @last_event_time.nil? || time > @last_event_time
    end

    def start_tail(event)
      @tail_base = {
        cursor: @cursor,
        last_stop_time: @last_stop_time,
        interval_duration: @interval_duration,
        stop_gap_duration: @stop_gap_duration,
        unconfirmed_gap_duration: @unconfirmed_gap_duration,
      }
      @tail = [event]
      @tail_keys = Set[event.to_a]
    end

    def push_tail(event)
      @tail << event
      @tail_keys << event.to_a
    end

    def clear_tail
      @tail = []
      @tail_keys = Set.new
      @tail_base = nil
    end

    def restore_base
      base = @tail_base
      @cursor = base[:cursor]
      @last_stop_time = base[:last_stop_time]
      @interval_duration = base[:interval_duration]
      @stop_gap_duration = base[:stop_gap_duration]
      @unconfirmed_gap_duration = base[:unconfirmed_gap_duration]
      @open = nil
      clear_tail
    end

    def to_h
      {
        device_id: @device_id,
        cursor: @cursor,
        recon_start: @recon_start,
        first_event_time: @first_event_time,
        last_event_time: @last_event_time,
        last_stop_time: @last_stop_time,
        open: @open && @open.dup,
        tail: @tail.map(&:to_a),
        tail_keys: @tail_keys.to_a,
        tail_base: @tail_base && @tail_base.dup,
        last_key: @last_key,
        interval_duration: @interval_duration,
        stop_gap_duration: @stop_gap_duration,
        unconfirmed_gap_duration: @unconfirmed_gap_duration,
        intervals_emitted: @intervals_emitted,
      }
    end

    def self.from_h(hash)
      state = new(hash[:device_id])
      state.cursor = hash[:cursor]
      state.recon_start = hash[:recon_start]
      state.first_event_time = hash[:first_event_time]
      state.last_event_time = hash[:last_event_time]
      state.last_stop_time = hash[:last_stop_time]
      state.open = hash[:open] && hash[:open].dup
      state.tail = hash[:tail].map { |row| Event.new(*row) }
      state.tail_keys = Set.new(hash[:tail_keys])
      state.tail_base = hash[:tail_base] && hash[:tail_base].dup
      state.last_key = hash[:last_key]
      state.interval_duration = hash[:interval_duration]
      state.stop_gap_duration = hash[:stop_gap_duration]
      state.unconfirmed_gap_duration = hash[:unconfirmed_gap_duration]
      state.intervals_emitted = hash[:intervals_emitted]
      state
    end
  end

  # Parses a time value: Numeric passes through, numeric strings are
  # converted, anything else is parsed as ISO8601.
  def self.parse_time(value)
    case value
    when nil
      nil
    when Numeric
      value
    when Time
      value.to_f
    else
      text = value.to_s
      Integer(text, exception: false) ||
        Float(text, exception: false) ||
        Time.iso8601(text).to_f
    end
  end

  # +sink+ receives emitted (closed) intervals:
  # * nil        - intervals are retained and available via #preview
  # * CSV        - rows are appended via CSV#<<
  # * callable   - called with each Interval
  # * other IO   - CSV lines (with header, unless header: false) are written
  def initialize(sink: nil, header: true)
    @sink = sink
    @devices = {}
    @archived = [] if sink.nil?
    @emitted_count = 0
    @duplicates = 0
    @rejected_late = 0
    if header && !sink.nil? && !sink.respond_to?(:call)
      if sink.is_a?(CSV)
        sink << INTERVAL_HEADERS
      else
        sink << CSV.generate_line(INTERVAL_HEADERS)
      end
    end
  end

  # Adds a single event.
  def add(device_id:, time:, kind:, status: nil, covered_from: nil)
    kind = kind.to_s
    unless KINDS.include?(kind)
      raise ArgumentError, "unknown event kind: #{kind.inspect}"
    end
    time = self.class.parse_time(time)
    covered_from = self.class.parse_time(covered_from)
    process_event(@devices[device_id] ||= DeviceState.new(device_id),
                  Event.new(time, kind, status, covered_from))
    self
  end

  # Adds a row given as a Hash (string or symbol keys) or an Array in
  # INPUT_HEADERS order.
  def <<(row)
    case row
    when Hash
      hash = row.transform_keys(&:to_s)
      add(device_id: hash["device_id"], time: hash["time"], kind: hash["kind"],
          status: hash["status"], covered_from: hash["covered_from"])
    when Array
      add(device_id: row[0], time: row[1], kind: row[2],
          status: row[3], covered_from: row[4])
    else
      raise ArgumentError, "unsupported row: #{row.inspect}"
    end
  end

  # Processes one CSV window (any object accepted by CSV() with headers).
  def load_window(input, **csv_options)
    CSV(input, headers: true, **csv_options).each do |row|
      self << row.to_h
    end
    self
  end

  # Closes every open interval at its last confirmed sample time.
  def flush
    @devices.each_value do |state|
      close_open(state, state.open[:last_sample_time]) if state.open
      state.clear_tail
    end
    self
  end

  # Currently open intervals (end = last confirmed sample time).
  def open_segments
    @devices.values.filter_map do |state|
      open = state.open
      next unless open
      Interval.new(device_id: state.device_id, status: open[:status],
                   start: open[:start], end: open[:last_sample_time],
                   sample_count: open[:sample_count])
    end
  end

  # What the archive looks like now: emitted intervals (only when no sink
  # was given) plus the open tail segments.
  def preview
    retained = @archived ? @archived.dup : []
    (retained + open_segments).sort_by { |i| [i.device_id, i.start, i.end] }
  end

  def stats
    {
      devices: @devices.size,
      retained_events: @devices.values.sum { |state| state.tail.size },
      emitted_intervals: @emitted_count,
      duplicates: @duplicates,
      rejected_late: @rejected_late,
    }
  end

  # Per-device balance: archived interval durations + declared stop gaps +
  # unconfirmed gaps must equal the covered source span.
  def reconciliation
    @devices.values.map do |state|
      accounted = state.interval_duration +
                  state.stop_gap_duration +
                  state.unconfirmed_gap_duration
      span = state.cursor && state.recon_start ? state.cursor - state.recon_start : 0
      {
        device_id: state.device_id,
        intervals: state.intervals_emitted,
        interval_duration: state.interval_duration,
        stop_gap_duration: state.stop_gap_duration,
        unconfirmed_gap_duration: state.unconfirmed_gap_duration,
        accounted_duration: accounted,
        span_duration: span,
        first_event_time: state.first_event_time,
        last_event_time: state.last_event_time,
        reconciled: accounted == span &&
                    (state.last_event_time.nil? || state.cursor == state.last_event_time),
      }
    end
  end

  def reconciled?
    reconciliation.all? { |entry| entry[:reconciled] }
  end

  # A Marshal-able deep copy of the internal state, for stop/restart.
  def snapshot
    Marshal.load(Marshal.dump(
      devices: @devices.transform_values(&:to_h),
      archived: @archived,
      emitted_count: @emitted_count,
      duplicates: @duplicates,
      rejected_late: @rejected_late
    ))
  end

  def self.restore(snapshot, sink: nil)
    archiver = new(sink: sink, header: false)
    archiver.send(:restore_snapshot, snapshot)
    archiver
  end

  private

  def restore_snapshot(snapshot)
    @devices = snapshot[:devices].transform_values { |h| DeviceState.from_h(h) }
    @archived = snapshot[:archived]
    @archived = [] if @archived.nil? && @sink.nil?
    @emitted_count = snapshot[:emitted_count]
    @duplicates = snapshot[:duplicates]
    @rejected_late = snapshot[:rejected_late]
  end

  def process_event(state, event)
    key = event.to_a
    if state.last_key == key || state.tail_keys.include?(key)
      @duplicates += 1
      return
    end
    if state.tail.empty? && state.cursor && event.time < state.cursor
      # Older than the sealed frontier: would touch closed segments.
      @rejected_late += 1
      return
    end
    state.note_bounds(event.time)
    if state.tail.empty?
      apply_fresh(state, event)
    elsif event.time < state.tail.last.time
      rebuild_tail(state, event)
    else
      apply_in_order(state, event)
    end
    state.last_key = key
  end

  # First event of a new tail (no open segment).
  def apply_fresh(state, event)
    if event.kind == KIND_STOP
      apply_stop(state, event.time)
    else
      state.start_tail(event)
      open_segment(state, event, effective_covered_from(state, event))
    end
  end

  # In-order event while a tail (open segment) exists.
  def apply_in_order(state, event)
    if event.kind == KIND_STOP
      apply_stop(state, event.time)
      state.clear_tail
      return
    end
    covered_from = effective_covered_from(state, event)
    open = state.open
    if open && open[:status] == event.status &&
       covered_from <= open[:last_sample_time]
      open[:last_sample_time] = event.time
      open[:sample_count] += 1
      state.cursor = event.time if event.time > state.cursor
      state.push_tail(event)
    else
      close_open(state, open[:last_sample_time]) if open
      state.clear_tail
      state.start_tail(event)
      open_segment(state, event, covered_from)
    end
  end

  # A late event landing inside the open tail: re-fold the tail from the
  # sealed frontier with the event inserted at its time position.
  def rebuild_tail(state, event)
    events = (state.tail + [event]).sort_by.with_index { |ev, i| [ev.time, i] }
    state.restore_base
    events.each do |tail_event|
      if state.tail.empty?
        apply_fresh(state, tail_event)
      else
        apply_in_order(state, tail_event)
      end
    end
  end

  def apply_stop(state, time)
    if state.open
      close_open(state, time)
    elsif state.cursor && time > state.cursor
      state.stop_gap_duration += time - state.cursor
      state.cursor = time
    end
    if state.last_stop_time.nil? || time > state.last_stop_time
      state.last_stop_time = time
    end
  end

  def open_segment(state, event, covered_from)
    start = covered_from
    if state.cursor.nil?
      state.recon_start = [state.first_event_time, start].min
      state.cursor = state.recon_start
    end
    if start > state.cursor
      gap = start - state.cursor
      if state.last_stop_time && state.last_stop_time >= state.cursor
        state.stop_gap_duration += gap
      else
        state.unconfirmed_gap_duration += gap
      end
      state.cursor = start
    elsif start < state.cursor
      start = state.cursor
    end
    state.open = {
      status: event.status,
      start: start,
      last_sample_time: event.time,
      sample_count: 1,
    }
    state.cursor = event.time if event.time > state.cursor
  end

  def close_open(state, at)
    open = state.open or return
    at = open[:start] if at < open[:start]
    state.interval_duration += at - open[:start]
    state.intervals_emitted += 1
    state.cursor = at if at > state.cursor
    state.open = nil
    emit(Interval.new(device_id: state.device_id, status: open[:status],
                      start: open[:start], end: at,
                      sample_count: open[:sample_count]))
  end

  # Coverage confirmation cannot cross a stop-sampling notice.
  def effective_covered_from(state, event)
    covered_from = event.covered_from
    if covered_from.nil? || covered_from > event.time
      covered_from = event.time
    end
    if state.last_stop_time &&
       covered_from < state.last_stop_time &&
       event.time >= state.last_stop_time
      covered_from = event.time
    end
    covered_from
  end

  def emit(interval)
    @emitted_count += 1
    case @sink
    when nil
      @archived << interval
    when CSV
      @sink << interval.to_row
    else
      if @sink.respond_to?(:call)
        @sink.call(interval)
      else
        @sink << CSV.generate_line(interval.to_row)
      end
    end
  end
end
