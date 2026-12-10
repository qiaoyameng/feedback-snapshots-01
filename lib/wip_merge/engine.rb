# frozen_string_literal: true

require "set"
require_relative "headers"
require_relative "model"

module WipMerge
  ShiftProgress = Struct.new(
    :key_id, :work_order, :station, :step, :shift, :business_date,
    :joint_status, :a_status, :b_status, :a_present, :b_present,
    :completed_trace, :rework_trace, :resign_trace,
    :a_claim, :b_claim, :group_id, :link_decision, :reason,
    :expected, :cross_version_refs, keyword_init: true
  )

  LinkDecision = Struct.new(
    :group_id, :work_order, :station, :step, :process_code,
    :member_occurrence_ids, :member_key_ids, :candidate_shifts,
    :declaration_id, :sign_id, :sign_evidence,
    :checks, :decision, :reason_code, :reason,
    :prior_decision, :cross_reopen, keyword_init: true
  )

  Conflict = Struct.new(
    :work_order, :station, :step, :shift, :business_date,
    :a_status, :b_status, :a_claim_text, :b_claim_text,
    :a_receipt_utc, :b_receipt_utc, :a_business_date, :b_business_date,
    :a_trace, :b_trace, keyword_init: true
  )

  ReopenedItem = Struct.new(
    :item_id, :level, :work_order, :station, :step, :shift, :business_date,
    :process_code, :group_id, :member_trace, :reopen_trace, :opened_at_utc,
    :basis, keyword_init: true
  )

  SupplementRow = Struct.new(
    :work_order, :station, :step, :shift, :business_date,
    :prior_status, :current_status, :changed, :late_trace, :reason,
    keyword_init: true
  )

  Result = Struct.new(
    :generated_at, :job_dir, :ingestion,
    :shift_rows, :link_decisions, :conflicts, :reopened, :supplement,
    :logical_items, :summary, :latest_publication, :publication_count,
    keyword_init: true
  )

  module Engine
    module_function

    def reconcile(ing)
      generated_at = Time.now.utc
      events = ing.events

      # --- universe of physical progress keys --------------------------------
      key_events = Hash.new { |h, k| h[k] = [] }
      events.each { |e| key_events[event_key(e, ing)] << e }

      universe = {}
      key_events.each_key { |k| universe[k] = true }
      ing.expected_keys.each do |k|
        universe[Keys.physical_key(k[:work_order], k[:station], k[:step], k[:shift], k[:business_date])] = true
      end
      ing.published.each do |p|
        universe[Keys.physical_key(p.work_order, p.station, p.step, p.shift, p.business_date)] = true
      end

      latest_pub = ing.published.group_by(&:publication_id).max_by { |id, rows| rows.map(&:published_at).compact.max || Time.at(0) }
      latest_pub_rows = latest_pub ? latest_pub[1] : []
      latest_pub_at = latest_pub_rows.map(&:published_at).compact.max
      pub_by_key = latest_pub_rows.each_with_object({}) do |p, h|
        h[Keys.physical_key(p.work_order, p.station, p.step, p.shift, p.business_date)] = p
      end

      # --- linkage candidates from new-B-table declarations -----------------
      decisions = evaluate_links(ing, events)
      merged_group_by_key = {}
      merged_receiving_ids = {}
      decisions.each do |d|
        next unless d.decision == "merged"
        d.member_key_ids.each { |kid| merged_group_by_key[kid] = d.group_id }
        merged_receiving_ids[d.group_id] = d.sign_evidence[:receiving_occurrence_id]
      end
      cross_event_uids = {}
      decisions.each do |d|
        next unless d.decision == "merged"
        recv = d.sign_evidence[:receiving_occurrence_id]
        events.each do |e|
          cross = e.occurrence_id == recv || e.ref_occurrence_id == recv
          cross_event_uids[e.uid] = d.group_id if cross
        end
      end

      # --- per-shift adjudication --------------------------------------------
      shift_rows = universe.keys.sort.map do |key|
        kid = Keys.key_id(key)
        wo, station, step, shift, bdate = key
        all = key_events[key] || []
        physical = all.reject { |e| cross_event_uids.key?(e.uid) }
        cross_refs = all.select { |e| cross_event_uids.key?(e.uid) }.map(&:source_ref).uniq

        by_site = ->(site, list) { list.select { |e| e.site == site } }
        a_events = by_site.call("A", physical)
        b_events = by_site.call("B", physical)
        joint = StateMachine.reduce(physical)
        chain_a = a_events.any? ? StateMachine.reduce(a_events) : nil
        chain_b = b_events.any? ? StateMachine.reduce(b_events) : nil

        expected = ing.expected_keys.any? do |k|
          Keys.physical_key(k[:work_order], k[:station], k[:step], k[:shift], k[:business_date]) == key
        end
        pub = pub_by_key[key]
        decision = decisions.find { |d| d.member_key_ids.include?(kid) }

        ShiftProgress.new(
          key_id: kid, work_order: wo, station: station, step: step, shift: shift,
          business_date: bdate,
          joint_status: joint.status,
          a_status: chain_a&.status, b_status: chain_b&.status,
          a_present: a_events.any?, b_present: b_events.any?,
          completed_trace: trace_for(joint, :completion),
          rework_trace: (joint.historical_reopen_event || joint.reopen_event)&.trace.to_s,
          resign_trace: (joint.effective_sign_event && joint.effective_sign_event.kind == :sign) ? joint.effective_sign_event.trace : "",
          a_claim: claim_text(chain_a), b_claim: claim_text(chain_b),
          group_id: merged_group_by_key[kid],
          link_decision: decision ? decision.decision : "",
          reason: row_reason(joint, a_events, b_events, expected, decision, events, wo, step),
          expected: expected || !pub.nil?,
          cross_version_refs: cross_refs.join(" / ")
        )
      end

      # --- cross-factory conflicts -------------------------------------------
      conflicts = build_conflicts(shift_rows, events, ing)

      # --- logical items (merged group = one item; otherwise one per shift) --
      logical_items = build_logical_items(shift_rows, decisions, events, ing)

      # --- reopened items -----------------------------------------------------
      reopened = logical_items.select { |li| li[:state].status == STATUS_REWORKED }.map do |li|
        state = li[:state]
        ReopenedItem.new(
          item_id: li[:item_id], level: li[:level], work_order: li[:work_order],
          station: li[:station], step: li[:step], shift: li[:shift] || "",
          business_date: li[:business_date] || "", process_code: li[:process_code] || "",
          group_id: li[:group_id], member_trace: li[:member_trace],
          reopen_trace: state.reopen_event&.trace.to_s,
          opened_at_utc: Headers.utc_iso(state.reopen_event&.confirmed_at),
          basis: li[:basis]
        )
      end

      # --- supplement list vs latest published snapshot ----------------------
      supplement = build_supplement(shift_rows, pub_by_key, latest_pub_at, events, ing)

      summary = summarize(shift_rows, decisions, conflicts, reopened, supplement, ing)

      Result.new(
        generated_at: generated_at, job_dir: ing.job_dir, ingestion: ing,
        shift_rows: shift_rows, link_decisions: decisions, conflicts: conflicts,
        reopened: reopened, supplement: supplement, logical_items: logical_items,
        summary: summary, latest_publication: latest_pub ? latest_pub[0] : nil,
        publication_count: ing.published.map(&:publication_id).uniq.size
      )
    end

    # ---- linkage gate ------------------------------------------------------

    def evaluate_links(ing, events)
      by_id = events.group_by { |e| e.occurrence_id.to_s }
      ing.declarations.map do |decl|
        group_id = "MG-#{decl.work_order}-#{decl.process_code || decl.id}"
        group_events = events.select do |e|
          e.work_order == decl.work_order && e.station == decl.station &&
            e.step == decl.step && e.process_code == decl.process_code && !decl.process_code.to_s.empty?
        end
        member_ids = decl.old_occurrence_ids.dup
        member_ids.concat(group_events.map(&:occurrence_id)).compact!
        member_ids = member_ids.reject(&:empty?).uniq

        member_events = member_ids.flat_map { |id| by_id[id] || [] }
        member_key_ids = member_events.map { |e| Keys.key_id(event_key(e, ing)) }.uniq
        candidate_shifts = member_events.map { |e| effective_shift(e, ing) }.compact.reject(&:empty?).uniq.sort
        candidate_shifts = decl.shifts if candidate_shifts.empty? && decl.shifts.any?

        sign = ing.signs.find do |s|
          s.work_order == decl.work_order &&
            (member_ids.include?(s.old_occurrence_id) ||
             (!decl.receiving_occurrence_id.empty? && s.receiving_occurrence_id == decl.receiving_occurrence_id))
        end

        sign_triple =
          !!sign &&
          !sign.old_occurrence_id.to_s.strip.empty? &&
          !sign.receiving_occurrence_id.to_s.strip.empty? &&
          !sign.business_shift.to_s.strip.empty?
        receiving_arrived = !decl.receiving_occurrence_id.to_s.empty? && !by_id[decl.receiving_occurrence_id.to_s].nil?
        originals_arrived = decl.old_occurrence_ids.all? { |id| !by_id[id.to_s].nil? } &&
                            decl.old_occurrence_ids.size >= 2
        separately_signed = decl.old_occurrence_ids.all? do |id|
          recs = by_id[id.to_s] || []
          recs.any? { |e| e.signed }
        end

        checks = {
          sign_present: !!sign,
          sign_triple: sign_triple,
          receiving_arrived: receiving_arrived,
          originals_arrived: originals_arrived,
          separately_signed: separately_signed
        }

        failure =
          if !sign
            ["no_qualifying_sign", "无签单：缺少同时写明旧发生号、接收发生号与业务班次的签单，仍记各自独立"]
          elsif !sign_triple
            ["sign_triple_incomplete", "签单未同时明确旧发生号/接收发生号/业务班次，不能归为同一次复检"]
          elsif !originals_arrived
            ["originals_not_all_arrived", "两个原发生未全部到齐，不能归并"]
          elsif !separately_signed
            ["originals_not_separately_signed", "两个原发生未分别签收，不能归并"]
          elsif !receiving_arrived
            ["receiving_occurrence_absent", "接收发生号在来件中不存在"]
          else
            [nil, ""]
          end

        prior = ing.published.find { |p| p.work_order == decl.work_order && p.link_decision.to_s =~ /独立|两次|independent/i }
        cross_reopen = false

        decision = failure[0] ? "independent" : "merged"
        reason =
          if failure[1].to_s.empty?
            "签单三要素齐全且两个原发生到齐并分别签收，归为同一次复检"
          else
            failure[1]
          end
        if decision == "merged"
          recv = decl.receiving_occurrence_id
          chain = StateMachine.reduce(events.select { |e|
            member_ids.include?(e.occurrence_id) || e.occurrence_id == recv || e.ref_occurrence_id == recv
          })
          cross_reopen = chain.status == STATUS_REWORKED
        end

        LinkDecision.new(
          group_id: group_id, work_order: decl.work_order, station: decl.station,
          step: decl.step, process_code: decl.process_code,
          member_occurrence_ids: member_ids, member_key_ids: member_key_ids,
          candidate_shifts: candidate_shifts,
          declaration_id: decl.id, sign_id: sign&.id,
          sign_evidence: {
            old_occurrence_id: sign&.old_occurrence_id,
            receiving_occurrence_id: sign&.receiving_occurrence_id || decl.receiving_occurrence_id,
            business_shift: sign&.business_shift,
            signed: sign&.signed
          },
          checks: checks, decision: decision, reason_code: failure[0] || "merged",
          reason: reason,
          prior_decision: prior ? "#{prior.publication_id}: #{prior.link_decision}" : "未检索到更早发布认定",
          cross_reopen: cross_reopen
        )
      end
    end

    # ---- conflicts ----------------------------------------------------------

    def build_conflicts(shift_rows, events, ing)
      out = []
      shift_rows.each do |r|
        next unless r.a_present && r.b_present && r.a_status && r.b_status && r.a_status != r.b_status
        key = [r.work_order, r.station, r.step, r.shift, r.business_date]
        a_chain = StateMachine.reduce(events.select { |e| event_key(e, ing) == key && e.site == "A" })
        b_chain = StateMachine.reduce(events.select { |e| event_key(e, ing) == key && e.site == "B" })
        a_ev = terminal_event(a_chain)
        b_ev = terminal_event(b_chain)
        out << Conflict.new(
          work_order: r.work_order, station: r.station, step: r.step, shift: r.shift,
          business_date: r.business_date,
          a_status: r.a_status, b_status: r.b_status,
          a_claim_text: claim_text(a_chain), b_claim_text: claim_text(b_chain),
          a_receipt_utc: Headers.utc_iso(a_ev&.confirmed_at),
          b_receipt_utc: Headers.utc_iso(b_ev&.confirmed_at),
          a_business_date: a_ev&.business_date || r.business_date,
          b_business_date: b_ev&.business_date || r.business_date,
          a_trace: a_ev&.trace.to_s, b_trace: b_ev&.trace.to_s
        )
      end
      out.sort_by { |c| [c.work_order, c.shift, c.a_receipt_utc] }
    end

    # ---- logical items ------------------------------------------------------

    def build_logical_items(shift_rows, decisions, events, ing)
      items = []
      merged = decisions.select { |d| d.decision == "merged" }
      covered_keys = merged.flat_map(&:member_key_ids).to_set

      merged.each do |d|
        ids = d.member_occurrence_ids + [d.sign_evidence[:receiving_occurrence_id]]
        chain_events = events.select do |e|
          ids.include?(e.occurrence_id) || ids.include?(e.ref_occurrence_id) ||
            d.member_key_ids.include?(Keys.key_id(event_key(e, ing)))
        end
        state = StateMachine.reduce(chain_events)
        member_traces = d.member_occurrence_ids.map do |oid|
          recs = events.select { |e| e.occurrence_id == oid }
          recs.map(&:trace).flatten.uniq.first(2).join(" / ")
        end.compact
        shifts = d.candidate_shifts.join("+")
        items << {
          item_id: d.group_id, level: "merged_cross_shift", group_id: d.group_id,
          work_order: d.work_order, station: d.station, step: d.step,
          shift: shifts, business_date: chain_events.map(&:business_date).max || "",
          process_code: d.process_code, state: state,
          member_trace: member_traces.join(" || "),
          basis: "签单 #{d.sign_id} 三要素齐全；两个原发生 #{d.member_occurrence_ids.join("、")} 到齐并分别签收"
        }
      end

      shift_rows.each do |r|
        next if covered_keys.include?(r.key_id)
        key = [r.work_order, r.station, r.step, r.shift, r.business_date]
        chain = StateMachine.reduce(events.select { |e| event_key(e, ing) == key })
        items << {
          item_id: "SI-#{r.key_id}", level: "shift", group_id: r.group_id,
          work_order: r.work_order, station: r.station, step: r.step,
          shift: r.shift, business_date: r.business_date, process_code: "",
          state: chain, member_trace: [r.completed_trace, r.rework_trace, r.resign_trace].reject(&:empty?).join(" / "),
          basis: "按工单+工位+班次独立核算"
        }
      end
      items.sort_by { |i| [i[:work_order], i[:shift].to_s, i[:item_id]] }
    end

    # ---- supplement ---------------------------------------------------------

    def build_supplement(shift_rows, pub_by_key, latest_pub_at, events, ing)
      rows = []
      shift_rows.each do |r|
        key = [r.work_order, r.station, r.step, r.shift, r.business_date]
        prior = pub_by_key[key]
        prior_status = prior&.status || ""
        next if prior_status == r.joint_status
        late = events.select { |e| event_key(e, ing) == key && latest_pub_at && e.confirmed_at && e.confirmed_at > latest_pub_at }
        late_trace = late.sort_by(&:confirmed_at).map(&:trace).join(" / ")
        reason =
          if prior.nil?
            "最新发布版无此键，作为新增进度补发"
          elsif late.any?
            "晚到凭据属于旧班次，来件确认 #{Headers.utc_iso(late.map(&:confirmed_at).min)} 晚于发布 #{Headers.utc_iso(latest_pub_at)}；状态 #{prior_status}→#{r.joint_status}"
          else
            "当前核算状态与已发布版不同：#{prior_status}→#{r.joint_status}"
          end
        rows << SupplementRow.new(
          work_order: r.work_order, station: r.station, step: r.step, shift: r.shift,
          business_date: r.business_date, prior_status: prior_status || "（未发布）",
          current_status: r.joint_status, changed: true, late_trace: late_trace, reason: reason
        )
      end
      rows.sort_by { |s| [s.work_order, s.business_date, s.shift] }
    end

    # ---- summary ------------------------------------------------------------

    def summarize(shift_rows, decisions, conflicts, reopened, supplement, ing)
      by_shift = Hash.new { |h, k| h[k] = { STATUS_COMPLETED => 0, STATUS_REWORKED => 0, STATUS_NO_REPORT => 0 } }
      shift_rows.each { |r| by_shift[r.shift || "（未标班次）"][r.joint_status] += 1 }
      {
        shift_buckets: by_shift,
        total_keys: shift_rows.size,
        completed: shift_rows.count { |r| r.joint_status == STATUS_COMPLETED },
        reworked: shift_rows.count { |r| r.joint_status == STATUS_REWORKED },
        no_report: shift_rows.count { |r| r.joint_status == STATUS_NO_REPORT },
        conflicts: conflicts.size,
        link_candidates: decisions.size,
        merged: decisions.count { |d| d.decision == "merged" },
        independent: decisions.count { |d| d.decision == "independent" },
        reopened_items: reopened.size,
        reopened_merged: reopened.count { |r| r.level == "merged_cross_shift" },
        supplement_work_orders: supplement.map(&:work_order).uniq,
        supplement_rows: supplement.size,
        source_files_read: ing.receipts.size,
        skipped_files: ing.skipped.size,
        events: ing.events.size
      }
    end

    # ---- helpers ------------------------------------------------------------

    def effective_shift(e, ing)
      override = ing.correction_overrides[e.occurrence_id] if e.occurrence_id && ing.respond_to?(:correction_overrides)
      if override && override[:shift] && !override[:shift].to_s.empty?
        override[:shift]
      else
        e.shift
      end
    end

    def event_key(e, ing = nil)
      shift = ing ? effective_shift(e, ing) : e.shift
      Keys.physical_key(e.work_order, e.station, e.step, shift, e.business_date)
    end

    def terminal_event(chain)
      return nil unless chain
      chain.status == STATUS_REWORKED ? chain.reopen_event : (chain.effective_sign_event || chain.completion_event)
    end

    def claim_text(chain)
      return "无来件" unless chain
      ev = terminal_event(chain)
      return chain.status unless ev
      "#{chain.status}｜#{ev.result_text}｜来件确认#{Headers.utc_iso(ev.confirmed_at)}｜#{ev.trace}"
    end

    def trace_for(chain, _kind)
      ev = chain.effective_sign_event || chain.completion_event
      ev ? ev.trace : ""
    end

    def row_reason(joint, a_events, b_events, expected, decision, all_events = [], wo = "", step = "")
      reasons = []
      if joint.status == STATUS_NO_REPORT
        if a_events.none? && b_events.none?
          b_other = all_events.any? { |e| e.site == "B" && e.work_order == wo && e.step != step }
          a_other = all_events.any? { |e| e.site == "A" && e.work_order == wo && e.step != step }
          if b_other
            reasons << "乙厂该工单有其他工序操作，但从未上报#{step}步骤（无报告）"
          elsif a_other
            reasons << "甲厂该工单有其他步骤横排记录，但该班次#{step}列为空"
          else
            reasons << (expected ? "工单清单/已发布版列示该进度，但两厂均无操作出现" : "两厂均无该工单阶段的任何来件")
          end
        elsif b_events.none?
          reasons << "乙厂操作流水从未上报该步骤"
        elsif a_events.none?
          reasons << "甲厂宽表该班次步骤列为空"
        end
      elsif joint.status == STATUS_REWORKED
        reasons << "复检完成后的返工使该次完成失效，且尚无重新签收恢复"
      elsif joint.status == STATUS_COMPLETED && joint.effective_sign_event&.kind == :sign && joint.reopen_event.nil?
        reasons << "经返工后重新签收，完成恢复"
      end
      if joint.status == STATUS_COMPLETED && reasons.none? { |r| r.include?("重新签收") }
        reasons << "同一工单/工位/班次的来件核对一致，当前为有效完成"
      end
      reasons << "跨班重关联认定=#{decision.decision}(#{decision.reason_code})" if decision && !decision.decision.empty?
      reasons.join("；")
    end
  end
end
