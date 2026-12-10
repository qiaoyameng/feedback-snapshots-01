# frozen_string_literal: true

require_relative "headers"

module WipMerge
  # One immutable appearance ("那次出现") of a progress event on a source sheet.
  # Every report row carries enough coordinates to return to this exact record.
  Event = Struct.new(
    :uid,                # internal unique id
    :site,               # "A" (甲厂) or "B" (乙厂)
    :source_file,        # absolute path of the source volume
    :source_rel,         # path relative to job dir
    :source_row,         # 1-based data row in the source file (CSV record index)
    :source_column,      # raw column name for wide-table cell origins
    :source_ref,         # human-readable coordinate, e.g. 甲厂宽表.csv:12!白班_复检
    :order_no,           # original factory document/order number (原单号)
    :work_order,         # reconciled work order key (工单)
    :station,           # workstation key (同一工位)
    :step,               # canonical step, e.g. 复检
    :process_code,       # original process number (原工序号)
    :shift,              # canonical shift: 白班 / 夜班
    :business_date,      # business day (业务日), YYYY-MM-DD
    :occurrence_id,      # the occurrence's own number (原发生号)
    :ref_occurrence_id,  # occurrence targeted by rework / re-sign
    :kind,               # :complete | :rework | :sign | :correction | :relink | :handoff
    :result_text,        # raw result/status wording
    :confirmed_at,       # UTC Time of incoming-message confirmation (来件确认)
    :event_at,           # optional operational timestamp
    :signed,             # whether this occurrence carries separate sign-off
    :signer,
    :raw,                # original row hash
    keyword_init: true
  ) do
    def trace
      parts = [source_ref]
      parts << "原单号=#{order_no}" if order_no && !order_no.empty?
      parts << "发生号=#{occurrence_id}" if occurrence_id && !occurrence_id.empty?
      parts.join(" / ")
    end
  end

  # A sign-off sheet row that can authorize a cross-shift re-link.
  LinkSign = Struct.new(
    :id, :source_file, :source_rel, :source_row,
    :work_order, :station, :step,
    :old_occurrence_id, :receiving_occurrence_id, :business_shift,
    :signed, :signer, :confirmed_at, :raw,
    keyword_init: true
  )

  # An approved single-shift correction (订正只批准其中一班).
  Correction = Struct.new(
    :id, :source_file, :source_rel, :source_row,
    :work_order, :station, :step, :process_code,
    :occurrence_id, :shift, :approved, :corrected_shift, :approved_shift,
    :confirmed_at, :raw,
    keyword_init: true
  )

  # A new factory-B table declaring that two shifts share one old process number.
  RelinkDecl = Struct.new(
    :id, :source_file, :source_rel, :source_row,
    :work_order, :station, :step, :process_code,
    :shifts, :old_occurrence_ids, :receiving_occurrence_id,
    :declaration_text, :confirmed_at, :raw,
    keyword_init: true
  )

  # A previously published snapshot row (immutable publication).
  PublishedRow = Struct.new(
    :publication_id, :published_at, :source_rel,
    :work_order, :station, :step, :shift, :business_date,
    :status, :link_group, :link_decision, :raw,
    keyword_init: true
  )

  ReadReceipt = Struct.new(
    :path, :rel_path, :kind, :sha256, :size_bytes, :mtime_utc,
    :delimiter, :header_count, :data_rows, :records, :read_at_utc,
    :role, :work_orders, :note,
    keyword_init: true
  )

  # Status vocabulary for the three displayed buckets.
  STATUS_COMPLETED = "已完成"
  STATUS_REWORKED  = "已返工"
  STATUS_NO_REPORT = "无报告"
  ENGLISH_STATUS = {
    STATUS_COMPLETED => "completed",
    STATUS_REWORKED => "reworked",
    STATUS_NO_REPORT => "no_report"
  }.freeze

  # A reduction of the immutable event chain for one progress target.
  ChainState = Struct.new(
    :status,                 # one of STATUS_*
    :completion_event,       # Event that established the completion
    :effective_sign_event,   # latest sign / re-sign restoring completion
    :reopen_event,           # currently open rework (nil once re-signed)
    :historical_reopen_event,# most recent rework in the chain (audit trail)
    :invalidated_event,      # completion occurrence invalidated by rework
    :events,                 # ordered events considered
    keyword_init: true
  )

  module StateMachine
    module_function

    # Reduce events (already collected for one target) into the current state.
    # Events are ordered by incoming-confirmation UTC; ties keep ingest order.
    def reduce(events)
      ordered = events.compact.sort_by.with_index { |e, i| [e.confirmed_at || Time.at(0), i] }
      state = STATUS_NO_REPORT
      completion = nil
      sign = nil
      reopen = nil
      historical_reopen = nil
      invalidated = nil

      ordered.each do |e|
        case e.kind
        when :complete
          state = STATUS_COMPLETED
          completion = e
          reopen = nil
          invalidated = nil
        when :sign
          # A first sign evidences completion; a later sign is 重新签收 and
          # restores a completion invalidated by rework.
          state = STATUS_COMPLETED
          sign = e
          reopen = nil
          invalidated ||= completion
          completion ||= e
        when :rework
          historical_reopen = e
          if state == STATUS_COMPLETED
            state = STATUS_REWORKED
            reopen = e
            invalidated = completion
          else
            # Returned before any recorded completion still counts as rework.
            state = STATUS_REWORKED
            reopen = e
          end
        when :correction, :relink, :handoff
          # These carry identity/linkage evidence, not terminal progress state.
        end
      end

      ChainState.new(
        status: state,
        completion_event: completion,
        effective_sign_event: sign,
        reopen_event: reopen,
        historical_reopen_event: historical_reopen,
        invalidated_event: invalidated,
        events: ordered
      )
    end
  end

  # Identity helpers shared by ingest and engine.
  module Keys
    module_function

    def physical_key(work_order, station, step, shift, business_date)
      [work_order.to_s.strip, station.to_s.strip, WipMerge::Headers.canonical_step(step),
       WipMerge::Headers.canonical_shift(shift) || shift.to_s.strip, business_date.to_s.strip]
    end

    def key_id(key)
      key.join("|")
    end

    def logical_id(work_order, station, step, process_code)
      "L#{[work_order, station, Headers.canonical_step(step), process_code].map { |x| x.to_s.strip }.join("-")}"
    end

    def site_name(site)
      site == "A" ? "甲厂" : "乙厂"
    end
  end
end
