# frozen_string_literal: true

module MeterReconciliation
  VERSION = "1.0.0"

  class Error < StandardError; end
  class CorrectionTargetError < Error; end
  class UnknownVersionError < Error; end
  class DuplicateVersionError < Error; end

  def self.index_by(collection)
    collection.each_with_object({}) do |item, index|
      key = yield(item)
      index[key] = item
    end
  end

  def self.coerce_number(value)
    return value if value.is_a?(Numeric)

    text = value.to_s.strip
    if text.match?(/\A[+-]?\d+\z/)
      text.to_i
    elsif text.match?(/\A[+-]?\d+\.\d+\z/)
      text.to_f
    elsif text.empty?
      nil
    else
      raise ArgumentError, "invalid numeric reading: #{value.inspect}"
    end
  end

  def self.parse_time(value)
    return nil if value.nil? || value.to_s.strip.empty?

    text = value.to_s.strip
    begin
      if text.match?(/\A\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?/)
        Time.parse(text.sub(" ", "T"))
      else
        Time.strptime(text, "%Y-%m-%d %H:%M:%S")
      end
    rescue ArgumentError
      Time.parse(text)
    end
  rescue ArgumentError
    nil
  end

  def self.iso_time(time)
    return nil if time.nil?

    time.iso8601
  end

  class SourceRef
    attr_reader :file, :row, :detail

    def initialize(file:, row:, detail: nil)
      @file = file
      @row = row
      @detail = detail
    end

    def label
      "#{File.basename(file.to_s)}:#{row}"
    end

    def to_h
      { "file" => file, "row" => row, "detail" => detail }
    end

    def self.from_h(hash)
      new(file: hash["file"], row: hash["row"], detail: hash["detail"])
    end

    def ==(other)
      other.is_a?(SourceRef) && file == other.file && row == other.row && detail == other.detail
    end
  end

  class Device
    attr_reader :device_id, :name, :confirmed

    def initialize(device_id:, name: nil, confirmed: true)
      @device_id = device_id.to_s
      @name = name.to_s if name
      @confirmed = confirmed
    end

    def confirmed?
      @confirmed
    end

    def to_h
      { "device_id" => device_id, "name" => name, "confirmed" => confirmed }
    end

    def self.from_h(hash)
      new(device_id: hash["device_id"], name: hash["name"], confirmed: hash["confirmed"] != false)
    end
  end

  class Event
    attr_reader :event_no, :device_id, :cycle_id, :shift, :shift_date,
                :occurred_at_text, :occurred_at, :reading, :sequence, :source

    def initialize(event_no:, device_id:, cycle_id:, reading:, source:,
                   shift: nil, shift_date: nil, occurred_at: nil, sequence: nil)
      @event_no = event_no.to_s
      @device_id = device_id.to_s
      @cycle_id = cycle_id.to_s
      @shift = shift.to_s if shift
      @shift_date = shift_date.to_s if shift_date
      @occurred_at_text = occurred_at.to_s if occurred_at
      @occurred_at = MeterReconciliation.parse_time(occurred_at)
      @reading = MeterReconciliation.coerce_number(reading)
      @sequence = sequence ? MeterReconciliation.coerce_number(sequence) : nil
      @source = source
    end

    def identity_key
      [device_id, cycle_id, event_no].freeze
    end

    def group_key
      "#{device_id}|#{cycle_id}"
    end

    def sort_rank(import_order)
      [occurred_at || Time.at(0), sequence || import_order, import_order].freeze
    end

    def to_h
      {
        "event_no" => event_no, "device_id" => device_id, "cycle_id" => cycle_id,
        "shift" => shift, "shift_date" => shift_date,
        "occurred_at" => occurred_at_text, "reading" => reading, "sequence" => sequence,
        "source" => source.to_h
      }
    end

    def self.from_h(hash)
      new(
        event_no: hash["event_no"], device_id: hash["device_id"], cycle_id: hash["cycle_id"],
        reading: hash["reading"], source: SourceRef.from_h(hash["source"]),
        shift: hash["shift"], shift_date: hash["shift_date"],
        occurred_at: hash["occurred_at"], sequence: hash["sequence"]
      )
    end
  end

  class WorkOrder
    attr_reader :work_order_id, :device_id, :cycle_id, :opening_total,
                :issued_at, :confirmed, :cycle_signature, :source

    def initialize(work_order_id:, device_id:, cycle_id:, opening_total:,
                   work_order: nil, issued_at: nil, confirmed: true, cycle_signature: nil, source: nil)
      @work_order_id = work_order_id.to_s
      @device_id = device_id.to_s
      @cycle_id = cycle_id.to_s
      @opening_total = MeterReconciliation.coerce_number(opening_total)
      @issued_at = issued_at.to_s if issued_at
      @confirmed = confirmed
      @cycle_signature = cycle_signature.to_s if cycle_signature
      @source = source
    end

    def confirmed?
      @confirmed
    end

    def group_key
      "#{device_id}|#{cycle_id}"
    end

    def to_h
      {
        "work_order_id" => work_order_id, "device_id" => device_id, "cycle_id" => cycle_id,
        "opening_total" => opening_total, "issued_at" => issued_at, "confirmed" => confirmed,
        "cycle_signature" => cycle_signature, "source" => source&.to_h
      }
    end

    def self.from_h(hash)
      new(
        work_order_id: hash["work_order_id"], device_id: hash["device_id"], cycle_id: hash["cycle_id"],
        opening_total: hash["opening_total"], issued_at: hash["issued_at"],
        confirmed: hash["confirmed"] != false, cycle_signature: hash["cycle_signature"],
        source: hash["source"] ? SourceRef.from_h(hash["source"]) : nil
      )
    end
  end

  class RestartRecord
    attr_reader :restart_id, :device_id, :cycle_id, :occurred_at_text, :occurred_at,
                :shift, :baseline_reading, :confirmed, :result_ref, :source

    def initialize(restart_id:, device_id:, baseline_reading: 0,
                   cycle_id: nil, occurred_at: nil, shift: nil,
                   confirmed: true, result_ref: nil, source: nil)
      @restart_id = restart_id.to_s
      @device_id = device_id.to_s
      @cycle_id = cycle_id.to_s if cycle_id
      @baseline_reading = MeterReconciliation.coerce_number(baseline_reading || 0)
      @occurred_at_text = occurred_at.to_s if occurred_at
      @occurred_at = MeterReconciliation.parse_time(occurred_at)
      @shift = shift.to_s if shift
      @confirmed = confirmed
      @result_ref = result_ref.to_s if result_ref
      @source = source
    end

    def confirmed?
      @confirmed
    end

    def group_key
      "#{device_id}|#{cycle_id}" if cycle_id
    end

    def to_h
      {
        "restart_id" => restart_id, "device_id" => device_id, "cycle_id" => cycle_id,
        "occurred_at" => occurred_at_text, "shift" => shift,
        "baseline_reading" => baseline_reading, "confirmed" => confirmed,
        "result_ref" => result_ref, "source" => source&.to_h
      }
    end

    def self.from_h(hash)
      new(
        restart_id: hash["restart_id"], device_id: hash["device_id"], cycle_id: hash["cycle_id"],
        baseline_reading: hash["baseline_reading"], occurred_at: hash["occurred_at"], shift: hash["shift"],
        confirmed: hash["confirmed"] != false, result_ref: hash["result_ref"],
        source: hash["source"] ? SourceRef.from_h(hash["source"]) : nil
      )
    end
  end

  class Correction
    attr_reader :correction_id, :device_id, :cycle_id, :target_event_no,
                :old_reading, :corrected_reading, :approved, :approved_at_text,
                :approved_at, :reason, :source

    def initialize(correction_id:, device_id:, cycle_id:, corrected_reading:,
                   old_reading: nil, target_event_no: nil, approved: true,
                   approved_at: nil, reason: nil, source: nil)
      raise ArgumentError, "correction requires old_reading or target_event_no" if old_reading.nil? && target_event_no.nil?
      @correction_id = correction_id.to_s
      @device_id = device_id.to_s
      @cycle_id = cycle_id.to_s
      @target_event_no = target_event_no.to_s if target_event_no
      @old_reading = MeterReconciliation.coerce_number(old_reading)
      @corrected_reading = MeterReconciliation.coerce_number(corrected_reading)
      @approved = approved
      @approved_at_text = approved_at.to_s if approved_at
      @approved_at = MeterReconciliation.parse_time(approved_at)
      @reason = reason.to_s if reason
      @source = source
    end

    def approved?
      @approved
    end

    def group_key
      "#{device_id}|#{cycle_id}"
    end

    def matches_event?(event, effective_reading)
      return false unless event.device_id == device_id && event.cycle_id == cycle_id

      if target_event_no && event.event_no == target_event_no
        return old_reading.nil? || old_reading == event.reading || old_reading == effective_reading
      end
      target_event_no.nil? && old_reading == event.reading
    end

    def to_h
      {
        "correction_id" => correction_id, "device_id" => device_id, "cycle_id" => cycle_id,
        "target_event_no" => target_event_no, "old_reading" => old_reading,
        "corrected_reading" => corrected_reading, "approved" => approved,
        "approved_at" => approved_at_text, "reason" => reason, "source" => source&.to_h
      }
    end

    def self.from_h(hash)
      new(
        correction_id: hash["correction_id"], device_id: hash["device_id"], cycle_id: hash["cycle_id"],
        target_event_no: hash["target_event_no"], old_reading: hash["old_reading"],
        corrected_reading: hash["corrected_reading"], approved: hash["approved"],
        approved_at: hash["approved_at"], reason: hash["reason"],
        source: hash["source"] ? SourceRef.from_h(hash["source"]) : nil
      )
    end
  end

  class PendingIssue
    attr_reader :code, :message, :ref

    def initialize(code:, message:, ref: nil)
      @code = code.to_s
      @message = message.to_s
      @ref = ref.to_s if ref
    end

    def to_h
      { "code" => code, "message" => message, "ref" => ref }
    end

    def self.from_h(hash)
      new(code: hash["code"], message: hash["message"], ref: hash["ref"])
    end

    def label
      ref ? "#{code}@#{ref}" : code
    end
  end

  class IncrementLine
    attr_accessor :version_id, :change
    attr_reader :line_key, :device_id, :cycle_id, :event_no, :shift, :shift_date,
                :occurred_at, :segment_index, :baseline_kind, :baseline_reading,
                :previous_reading, :reading, :original_reading, :increment,
                :status, :correction_id, :restart_id, :source, :pending_reasons

    def initialize(line_key:, device_id:, cycle_id:, event_no:, reading:, increment:,
                   status:, source:, version_id: nil, change: "unchanged",
                   shift: nil, shift_date: nil, occurred_at: nil, segment_index: 0,
                   baseline_kind: nil, baseline_reading: nil, previous_reading: nil,
                   original_reading: nil, correction_id: nil, restart_id: nil,
                   pending_reasons: [])
      @line_key = line_key
      @device_id = device_id
      @cycle_id = cycle_id
      @event_no = event_no
      @shift = shift
      @shift_date = shift_date
      @occurred_at = occurred_at
      @segment_index = segment_index
      @baseline_kind = baseline_kind
      @baseline_reading = baseline_reading
      @previous_reading = previous_reading
      @reading = reading
      @original_reading = original_reading || reading
      @increment = increment
      @status = status
      @correction_id = correction_id
      @restart_id = restart_id
      @source = source
      @pending_reasons = pending_reasons.dup
      @version_id = version_id
      @change = change
    end

    def zero?
      increment == 0
    end

    def confirmed?
      status == "confirmed" || status == "zero"
    end

    def source_label
      source&.label
    end

    def to_h
      {
        "version_id" => version_id, "line_key" => line_key,
        "device_id" => device_id, "cycle_id" => cycle_id, "event_no" => event_no,
        "shift" => shift, "shift_date" => shift_date, "occurred_at" => occurred_at,
        "segment_index" => segment_index, "baseline_kind" => baseline_kind,
        "baseline_reading" => baseline_reading, "previous_reading" => previous_reading,
        "reading" => reading, "original_reading" => original_reading, "increment" => increment,
        "status" => status, "change" => change, "correction_id" => correction_id,
        "restart_id" => restart_id, "source" => source&.to_h, "pending_reasons" => pending_reasons
      }
    end

    def self.from_h(hash)
      new(
        line_key: hash["line_key"], device_id: hash["device_id"], cycle_id: hash["cycle_id"],
        event_no: hash["event_no"], reading: hash["reading"], increment: hash["increment"],
        status: hash["status"], source: hash["source"] ? SourceRef.from_h(hash["source"]) : nil,
        version_id: hash["version_id"], change: hash["change"] || "unchanged",
        shift: hash["shift"], shift_date: hash["shift_date"], occurred_at: hash["occurred_at"],
        segment_index: hash["segment_index"] || 0, baseline_kind: hash["baseline_kind"],
        baseline_reading: hash["baseline_reading"], previous_reading: hash["previous_reading"],
        original_reading: hash["original_reading"], correction_id: hash["correction_id"],
        restart_id: hash["restart_id"], pending_reasons: hash["pending_reasons"] || []
      )
    end
  end

  class GroupResult
    attr_reader :group_key, :device_id, :cycle_id, :status, :lines, :issues, :credentials,
                :total_increment, :confirmed_total, :shift_totals, :reread_rows,
                :applied_correction_ids

    def initialize(group_key:, device_id:, cycle_id:, status:, lines:, issues: [],
                   credentials: {}, reread_rows: 0, applied_correction_ids: [])
      @group_key = group_key
      @device_id = device_id
      @cycle_id = cycle_id
      @status = status
      @lines = lines
      @issues = issues
      @credentials = credentials
      @reread_rows = reread_rows
      @applied_correction_ids = applied_correction_ids.uniq
      @confirmed_lines = lines.select(&:confirmed?)
      @total_increment = lines.sum(0) { |line| line.increment || 0 }
      @confirmed_total = @confirmed_lines.sum(0, &:increment)
      @shift_totals = build_shift_totals(@confirmed_lines)
    end

    def confirmed?
      status == "confirmed"
    end

    def pending?
      status == "pending"
    end

    def pending_reason_codes
      issues.map(&:code).uniq
    end

    def to_h
      {
        "group_key" => group_key, "device_id" => device_id, "cycle_id" => cycle_id,
        "status" => status, "issues" => issues.map(&:to_h), "credentials" => credentials,
        "reread_rows" => reread_rows, "applied_correction_ids" => applied_correction_ids,
        "lines" => lines.map(&:to_h)
      }
    end

    def self.from_h(hash)
      lines = (hash["lines"] || []).map { |line_h| IncrementLine.from_h(line_h) }
      new(
        group_key: hash["group_key"], device_id: hash["device_id"], cycle_id: hash["cycle_id"],
        status: hash["status"], lines: lines,
        issues: (hash["issues"] || []).map { |issue_h| PendingIssue.from_h(issue_h) },
        credentials: hash["credentials"] || {}, reread_rows: hash["reread_rows"] || 0,
        applied_correction_ids: hash["applied_correction_ids"] || []
      )
    end

    private

    def build_shift_totals(confirmed_lines)
      totals = Hash.new(0)
      confirmed_lines.each do |line|
        bucket = [line.shift_date, line.shift].compact.join("/")
        bucket = line.shift.to_s if bucket.empty?
        totals[bucket] += line.increment
      end
      totals
    end
  end

  class Replacement
    attr_reader :line_key, :device_id, :cycle_id, :event_no, :correction_id,
                :old_version_id, :new_version_id, :kind, :old_reading, :new_reading,
                :old_increment, :new_increment, :followers

    def initialize(line_key:, device_id:, cycle_id:, event_no:, correction_id:,
                   old_version_id:, new_version_id:, kind:, old_reading:, new_reading:,
                   old_increment:, new_increment:, followers: [])
      @line_key = line_key
      @device_id = device_id
      @cycle_id = cycle_id
      @event_no = event_no
      @correction_id = correction_id
      @old_version_id = old_version_id
      @new_version_id = new_version_id
      @kind = kind
      @old_reading = old_reading
      @new_reading = new_reading
      @old_increment = old_increment
      @new_increment = new_increment
      @followers = followers
    end

    def to_h
      {
        "line_key" => line_key, "device_id" => device_id, "cycle_id" => cycle_id,
        "event_no" => event_no, "correction_id" => correction_id,
        "old_version_id" => old_version_id, "new_version_id" => new_version_id, "kind" => kind,
        "old_reading" => old_reading, "new_reading" => new_reading,
        "old_increment" => old_increment, "new_increment" => new_increment,
        "followers" => followers
      }
    end

    def self.from_h(hash)
      new(
        line_key: hash["line_key"], device_id: hash["device_id"], cycle_id: hash["cycle_id"],
        event_no: hash["event_no"], correction_id: hash["correction_id"],
        old_version_id: hash["old_version_id"], new_version_id: hash["new_version_id"],
        kind: hash["kind"], old_reading: hash["old_reading"], new_reading: hash["new_reading"],
        old_increment: hash["old_increment"], new_increment: hash["new_increment"],
        followers: hash["followers"] || []
      )
    end
  end

  class DiffEntry
    attr_reader :line_key, :device_id, :cycle_id, :event_no, :change,
                :old_line, :new_line

    def initialize(line_key:, change:, old_line: nil, new_line: nil)
      @line_key = line_key
      @change = change
      @old_line = old_line
      @new_line = new_line
      source = new_line || old_line
      @device_id = source&.device_id
      @cycle_id = source&.cycle_id
      @event_no = source&.event_no
    end

    def changed?
      change != "unchanged"
    end

    def to_h
      {
        "line_key" => line_key, "device_id" => device_id, "cycle_id" => cycle_id,
        "event_no" => event_no, "change" => change,
        "old_reading" => old_line&.reading, "new_reading" => new_line&.reading,
        "old_increment" => old_line&.increment, "new_increment" => new_line&.increment
      }
    end
  end

  class VersionDiff
    attr_reader :from_version_id, :to_version_id, :entries, :replacements

    def initialize(from_version_id:, to_version_id:, entries:, replacements: [])
      @from_version_id = from_version_id
      @to_version_id = to_version_id
      @entries = entries
      @replacements = replacements
    end

    def changed_entries
      entries.select(&:changed?)
    end

    def changed_keys
      changed_entries.map(&:line_key)
    end

    def to_h
      {
        "from_version_id" => from_version_id, "to_version_id" => to_version_id,
        "entries" => entries.map(&:to_h), "replacements" => replacements.map(&:to_h)
      }
    end
  end

  class BatchVersion
    attr_reader :id, :sequence, :kind, :trigger, :created_at, :parent_id,
                :groups, :replacements, :stats, :applied_correction_ids,
                :confirmed_total, :pending_group_keys, :input_summary

    def initialize(id:, sequence:, kind:, trigger:, created_at:, groups:,
                   parent_id: nil, replacements: [], stats: {},
                   applied_correction_ids: [], input_summary: {})
      @id = id
      @sequence = sequence
      @kind = kind
      @trigger = trigger
      @created_at = created_at
      @parent_id = parent_id
      @groups = groups
      @replacements = replacements
      @stats = stats
      @applied_correction_ids = applied_correction_ids
      @input_summary = input_summary
      @confirmed_total = groups.select(&:confirmed?).sum(&:confirmed_total)
      @pending_group_keys = groups.select(&:pending?).map(&:group_key)
      @complete = true
    end

    def complete?
      @complete
    end

    def group(group_key)
      groups.find { |group| group.group_key == group_key }
    end

    def lines
      groups.flat_map(&:lines)
    end

    def confirmed_groups
      groups.select(&:confirmed?)
    end

    def pending_groups
      groups.select(&:pending?)
    end

    def diff_against(other)
      VersionDiffBuilder.build(self, other)
    end

    def freeze_snapshot!
      freeze
      groups.each { |group| group.lines.each(&:freeze) ; group.freeze }
      replacements.each(&:freeze)
    end

    def to_h
      {
        "id" => id, "sequence" => sequence, "kind" => kind, "trigger" => trigger,
        "created_at" => created_at, "parent_id" => parent_id,
        "groups" => groups.map(&:to_h), "replacements" => replacements.map(&:to_h),
        "stats" => stats, "applied_correction_ids" => applied_correction_ids,
        "input_summary" => input_summary
      }
    end

    def self.from_h(hash)
      version = new(
        id: hash["id"], sequence: hash["sequence"], kind: hash["kind"], trigger: hash["trigger"],
        created_at: hash["created_at"], parent_id: hash["parent_id"],
        groups: (hash["groups"] || []).map { |group_h| GroupResult.from_h(group_h) },
        replacements: (hash["replacements"] || []).map { |rep_h| Replacement.from_h(rep_h) },
        stats: hash["stats"] || {}, applied_correction_ids: hash["applied_correction_ids"] || [],
        input_summary: hash["input_summary"] || {}
      )
      version.freeze_snapshot!
      version
    end
  end

  class VersionDiffBuilder
    def self.build(from_version, to_version)
      old_lines = MeterReconciliation.index_by(from_version.lines, &:line_key)
      new_lines = MeterReconciliation.index_by(to_version.lines, &:line_key)
      keys = (old_lines.keys + new_lines.keys).uniq
      entries = keys.map do |key|
        old_line = old_lines[key]
        new_line = new_lines[key]
        change =
          if old_line.nil?
            "added"
          elsif new_line.nil?
            "removed"
          elsif old_line.reading != new_line.reading || old_line.increment != new_line.increment ||
                old_line.status != new_line.status
            new_line.change == "replaced" ? "replaced" : "recomputed"
          else
            "unchanged"
          end
        DiffEntry.new(line_key: key, change: change, old_line: old_line, new_line: new_line)
      end
      replacements = to_version.replacements.select { |rep| rep.old_version_id == from_version.id }
      VersionDiff.new(
        from_version_id: from_version.id, to_version_id: to_version.id,
        entries: entries, replacements: replacements
      )
    end
  end
end
