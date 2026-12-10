# frozen_string_literal: true

module MeterReconciliation
  module Engine
    BLOCKING_ISSUE_CODES = %w[
      unconfirmed_device cycle_not_signed missing_work_order_opening
      unconfirmed_restart unexplained_reading_drop correction_awaiting_approval
      correction_target_unmatched missing_reading
    ].freeze

    module_function

    def build_group(group_key, events, ledger, reread_counter, shift_counter)
      device_id, cycle_id = group_key.split("|", 2)
      issues = []
      credentials = {}
      applied_correction_ids = []

      sorted_events = sort_events(events)
      sorted_events.each do |event|
        reread_counter[group_key] += 1
        shift_bucket = [event.shift_date, event.shift].compact.join("/")
        shift_bucket = event.shift.to_s if shift_bucket.empty?
        shift_counter["#{group_key}##{shift_bucket}"] += 1
      end

      device = ledger.device(device_id)
      if ledger.devices_registry_present?
        if device.nil?
          issues << PendingIssue.new(code: "unconfirmed_device",
                                     message: "机台 #{device_id} 不在已确认机台名册中", ref: device_id)
        elsif !device.confirmed?
          issues << PendingIssue.new(code: "unconfirmed_device",
                                     message: "机台 #{device_id} 尚未确认", ref: device_id)
        end
      end
      credentials["device_confirmed"] = device.nil? ? !ledger.devices_registry_present? : device.confirmed?

      work_order = ledger.work_order_for(group_key)
      if work_order.nil?
        issues << PendingIssue.new(code: "missing_work_order_opening",
                                   message: "工单未提供周期 #{cycle_id} 首笔起始总量", ref: cycle_id)
        credentials["work_order_opening"] = false
        credentials["cycle_signed"] = false
      else
        credentials["work_order_opening"] = work_order.confirmed? && !work_order.opening_total.nil?
        credentials["cycle_signed"] = work_order.confirmed? &&
                                      (!work_order.cycle_signature.nil? || ledger.cycle_signed?(device_id, cycle_id))
        unless credentials["work_order_opening"]
          issues << PendingIssue.new(code: "missing_work_order_opening",
                                     message: "工单 #{work_order.work_order_id} 的起始总量缺失或未确认",
                                     ref: work_order.work_order_id)
        end
        unless credentials["cycle_signed"]
          issues << PendingIssue.new(code: "cycle_not_signed",
                                     message: "周期 #{cycle_id} 缺少设备签核", ref: cycle_id)
        end
      end

      restarts = ledger.restarts_for(group_key).sort_by { |record| record.occurred_at || Time.at(0) }
      confirmed_restarts = restarts.select(&:confirmed?)
      restarts.reject(&:confirmed?).each do |record|
        issues << PendingIssue.new(code: "unconfirmed_restart",
                                  message: "重启记录 #{record.restart_id} 尚未单独确认",
                                  ref: record.restart_id)
      end

      corrections = ledger.corrections_for(group_key).sort_by do |correction|
        [correction.approved_at || Time.at(0), correction.correction_id]
      end
      corrections.reject(&:approved?).each do |correction|
        issues << PendingIssue.new(code: "correction_awaiting_approval",
                                   message: "勘误 #{correction.correction_id} 尚未获准",
                                   ref: correction.correction_id)
      end

      effective_readings = {}
      correction_by_key = {}
      sorted_events.each { |event| effective_readings[event.identity_key] = event.reading }
      corrections.select(&:approved?).each do |correction|
        target = sorted_events.find do |event|
          correction.matches_event?(event, effective_readings[event.identity_key])
        end
        if target.nil?
          raise CorrectionTargetError,
                "勘误 #{correction.correction_id} 点名的旧读数 #{correction.old_reading.inspect} " \
                "在 #{group_key} 中找不到对应原事件"
        end
        effective_readings[target.identity_key] = correction.corrected_reading
        correction_by_key[target.identity_key] = correction
        applied_correction_ids << correction.correction_id
      end

      lines = walk_chain(
        group_key: group_key, device_id: device_id, cycle_id: cycle_id,
        events: sorted_events, effective_readings: effective_readings,
        correction_by_key: correction_by_key, work_order: work_order,
        confirmed_restarts: confirmed_restarts, unconfirmed_restarts: restarts.reject(&:confirmed?),
        issues: issues
      )

      has_pending_line = lines.any? { |line| line.status == "pending" }
      blocking_issue = issues.any? { |issue| BLOCKING_ISSUE_CODES.include?(issue.code) }
      status = (has_pending_line || blocking_issue) ? "pending" : "confirmed"

      GroupResult.new(
        group_key: group_key, device_id: device_id, cycle_id: cycle_id, status: status,
        lines: lines, issues: issues, credentials: credentials,
        reread_rows: reread_counter[group_key],
        applied_correction_ids: applied_correction_ids
      )
    end

    def sort_events(events)
      events.each_with_index.sort_by { |event, index| event.sort_rank(index) }.map(&:first)
    end

    def walk_chain(group_key:, device_id:, cycle_id:, events:, effective_readings:,
                   correction_by_key:, work_order:, confirmed_restarts:,
                   unconfirmed_restarts:, issues:)
      lines = []
      previous_effective = nil
      segment_index = -1
      segment_baseline = nil
      baseline_kind = nil
      active_restart_id = nil

      events.each do |event|
        effective = effective_readings[event.identity_key]
        restart_index = confirmed_restarts.count do |restart|
          restart.occurred_at && event.occurred_at && restart.occurred_at <= event.occurred_at
        end

        if restart_index != segment_index
          segment_index = restart_index
          if segment_index.zero?
            segment_baseline = work_order&.opening_total
            baseline_kind = "work_order_opening"
            active_restart_id = nil
          else
            restart = confirmed_restarts[segment_index - 1]
            segment_baseline = restart.baseline_reading
            baseline_kind = "restart_reset"
            active_restart_id = restart.restart_id
          end
          previous_effective = nil
        end

        is_segment_first = previous_effective.nil?
        baseline_reading = is_segment_first ? segment_baseline : previous_effective
        previous_reading = baseline_reading

        reasons = []
        increment =
          if baseline_reading.nil? || effective.nil?
            nil
          else
            effective - baseline_reading
          end

        if event.reading.nil?
          reasons << "missing_reading"
          issues << PendingIssue.new(code: "missing_reading",
                                     message: "事件 #{event.event_no} 缺少原读数", ref: event.event_no)
        end

        if increment.nil? && reasons.empty?
          reasons << "missing_work_order_opening"
        elsif increment.negative?
          reasons << "unexplained_reading_drop"
          issues << PendingIssue.new(
            code: "unexplained_reading_drop",
            message: "事件 #{event.event_no} 读数由 #{previous_reading} 降至 #{effective}，" \
                     "无已确认重启或获准勘误解释",
            ref: event.event_no
          )
          nearby = unconfirmed_restarts.find do |restart|
            restart.occurred_at && event.occurred_at &&
              (event.occurred_at - restart.occurred_at).abs <= 3600
          end
          if nearby
            reasons << "unconfirmed_restart"
            issues << PendingIssue.new(
              code: "unconfirmed_restart",
              message: "读数下降附近存在未确认重启记录 #{nearby.restart_id}",
              ref: nearby.restart_id
            )
          end
        end

        status =
          if reasons.empty?
            increment.zero? ? "zero" : "confirmed"
          else
            "pending"
          end

        correction = correction_by_key[event.identity_key]
        line = IncrementLine.new(
          line_key: [device_id, cycle_id, event.event_no].join("|"),
          device_id: device_id, cycle_id: cycle_id, event_no: event.event_no,
          shift: event.shift, shift_date: event.shift_date,
          occurred_at: event.occurred_at_text, segment_index: segment_index,
          baseline_kind: is_segment_first ? baseline_kind : "previous_reading",
          baseline_reading: baseline_reading, previous_reading: previous_reading,
          reading: effective, original_reading: event.reading,
          increment: increment, status: status,
          correction_id: correction&.correction_id,
          restart_id: is_segment_first && baseline_kind == "restart_reset" ? active_restart_id : nil,
          source: event.source, pending_reasons: reasons
        )
        lines << line
        previous_effective = effective
      end

      lines
    end
  end
end
