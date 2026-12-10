# frozen_string_literal: true

# == 代收款月账 / 底账 / 勘误 / 跨期调账
#
# CSV::Ledger implements month-close rules for old receivables:
#
# * A monthly ledger is signed as an immutable edition (+LedgerVersion+).
#   Receipt numbers may be reused across periods, so lines are keyed by
#   +sequence+ inside an edition.
# * June is an :exclusive edition (tax separate); July onward is :inclusive
#   (the printed amount already contains tax). Statements expose net, tax,
#   the printed-basis total and gross (net + tax).
# * A correction (+Correction+) replaces the amount of one cited line in one
#   explicit ledger edition. Corrections may arrive before that edition is
#   signed; they are parked and reported in Statement#pending with an explicit
#   amount until the edition arrives.
# * A waiver (+Waiver+) changes net only. Tax remains exactly the tax signed
#   on the cited base ledger.
# * Retransmitting the identical correction or waiver is idempotent; only a
#   changed payload under the same key is rejected.
# * A cross-period adjustment (+Adjustment+) may replace exactly one line
#   reference on each side. Source deduction must equal target addition. It is
#   not applied to either period until the source period is fully present and
#   has no pending correction or waiver.
# * Statements are recomputable at an explicit journal +cut+; an issued
#   statement can be reopened exactly at its original cut.
# * Two new periods received together are staged and committed through one
#   +Batch+. Staged ledgers are invisible and recovery is all-or-nothing, so
#   no temporarily one-sided posting can be observed.
# * #verify_recovery reads only the two lines referenced by an adjustment and
#   the batch's own signed total; Audit records exactly those reads.
#
# Daily ledgers are released only after a ready monthly statement has been
# issued for that period.
require_relative "ledger/amount"
require_relative "ledger/errors"
require_relative "ledger/model"

class CSV
  class Ledger
    Event = Struct.new(:sequence, :type, :payload, :occurred_at,
                       keyword_init: true)

    attr_reader :audit

    def initialize
      @events = []
      @audit = Audit.new
      @staged = {}
      @issued = []
    end

    def cut
      @events.size
    end

    def events
      @events.dup
    end

    def ledgers(period = nil)
      active = active_ledgers_at(cut)
      period ? active[period] : active
    end

    def issued_statements
      @issued.dup
    end

    # Imports one signed base-ledger edition (底账版次) as one journal event.
    # When two new periods must become visible together, use #import_batch.
    def import_ledger(period:, id:, tax_profile:, signed_total:, entries:,
                      signature: nil, batch_id: nil, occurred_at: nil)
      ledger = LedgerVersion.new(
        id: id,
        period: period,
        tax_profile: tax_profile,
        signed_total: signed_total,
        entries: entries,
        signature: signature,
        batch_id: batch_id,
      )
      ensure_ledger_key_free!(ledger.key)
      @events << event(:ledger, ledger, occurred_at)
      ledger
    end

    # Stages and commits a batch atomically.
    def import_batch(batch, ledgers, occurred_at: nil)
      batch = coerce_batch(batch)
      stage_batch(batch, ledgers)
      commit_batch(batch.id, occurred_at: occurred_at)
    end

    def stage_batch(batch, ledgers)
      batch = coerce_batch(batch)
      if @staged.key?(batch.id)
        raise IncompleteImport, "batch #{batch.id} is already staged"
      end
      if committed_batch?(batch.id)
        raise IncompleteImport, "batch #{batch.id} is already committed"
      end

      @staged[batch.id] = {
        batch: batch,
        ledgers: ledgers.map { |ledger| coerce_ledger(ledger) },
      }.dup
    end

    # Adds one ledger to a staged batch. Nothing becomes visible yet. This is
    # the crash window in which finance has received one of the two new ledgers.
    def stage_ledger(batch, ledger)
      batch = coerce_batch(batch)
      state = @staged[batch.id] ||= { batch: batch, ledgers: [] }
      ledger = coerce_ledger(ledger)
      if state[:ledgers].any? { |staged| staged.key == ledger.key }
        raise DuplicateLedger, "ledger #{ledger.key.inspect} is already staged"
      end
      if committed_ledger?(ledger.key)
        raise DuplicateLedger, "ledger #{ledger.key.inspect} is already signed"
      end

      state[:ledgers] << ledger
      ledger
    end

    def staged(batch_id)
      state = @staged[batch_id]
      state && state[:ledgers].dup
    end

    # Commits a staged batch as exactly one journal event.
    #
    # Validation covers the expected periods, no duplicate periods, and the
    # batch's own signed total. On any mismatch nothing is appended, so readers
    # can never observe a temporarily one-sided posting.
    def commit_batch(batch_id, occurred_at: nil)
      state = @staged.fetch(batch_id) do
        raise IncompleteImport, "batch #{batch_id} is not staged"
      end
      batch = state[:batch]
      ledgers = state[:ledgers]

      periods = ledgers.map(&:period)
      if periods.uniq.size != periods.size
        raise IncompleteImport, "batch #{batch_id} has duplicate periods"
      end
      unless batch.expected_periods == periods.sort
        raise IncompleteImport,
              "batch #{batch_id} expected #{batch.expected_periods.inspect}, " \
              "staged #{periods.sort.inspect}"
      end
      if batch.signed_total.nil?
        raise IncompleteImport, "batch #{batch_id} has no signed total"
      end

      batch_total = batch_total_of(ledgers)
      unless batch_total == batch.signed_total
        raise SignedTotalMismatch,
              "batch #{batch_id} staged total #{batch_total} != " \
              "signed #{batch.signed_total}"
      end

      ledgers.each { |ledger| ensure_ledger_key_free!(ledger.key) }

      @events << event(:batch, { batch: batch, ledgers: ledgers }, occurred_at)
      @staged.delete(batch_id)
      batch
    end

    # Recovers an interrupted batch receipt.
    #
    # Incomplete staging is never published: the result is :incomplete with
    # zero postings and the journal is untouched. A complete staged batch is
    # committed in one event. Statements issued at earlier cuts stay reopenable.
    def recover(batch, occurred_at: nil)
      batch = coerce_batch(batch)
      state = @staged[batch.id]
      unless state
        status = committed_batch?(batch.id) ? :committed : :missing
        return { status: status, batch_id: batch.id, postings: 0 }
      end

      periods = state[:ledgers].map(&:period)
      expected = batch.expected_periods
      if periods.sort != expected || periods.size != expected.size
        return {
          status: :incomplete,
          batch_id: batch.id,
          postings: 0,
          missing_periods: expected - periods,
        }
      end

      commit_batch(batch.id, occurred_at: occurred_at)
      { status: :committed, batch_id: batch.id, postings: 1 }
    end

    # Records a correction. Retransmission of the identical correction is
    # idempotent; a different payload under the same key is rejected.
    def add_correction(**attributes)
      correction = Correction.new(**attributes)
      existing = find_correction(correction.key)
      if existing
        unless existing.same_payload?(correction)
          raise DuplicateCorrection,
                "correction #{correction.period}/#{correction.id} already exists"
        end
        return existing
      end

      @events << event(:correction, correction)
      correction
    end

    # Records a waiver (减免). Net-only; tax is never touched. Receiving the
    # identical waiver again is idempotent.
    def add_waiver(**attributes)
      waiver = Waiver.new(**attributes)
      existing = find_waiver(waiver.key)
      if existing
        unless existing.same_payload?(waiver)
          raise DuplicateCorrection,
                "waiver #{waiver.period}/#{waiver.id} already exists"
        end
        return existing
      end

      @events << event(:waiver, waiver)
      waiver
    end

    # Records one signed cross-period adjustment (跨期调账). Validation of the
    # single reference on each side and of deduct == add happens immediately;
    # application waits until the source period is fully present.
    def add_adjustment(**attributes)
      adjustment = Adjustment.new(**attributes)
      if find_adjustment(adjustment.id)
        raise DuplicateAdjustment, "adjustment #{adjustment.id} already exists"
      end

      @events << event(:adjustment, adjustment)
      adjustment
    end

    # Recomputes a period at an explicit journal cut.
    #
    # The result depends only on (period, cut), so an already issued statement
    # can be reproduced exactly. Corrections that cite a missing or superseded
    # ledger edition are disclosed in +pending+ rather than dropped.
    def statement(period, cut: self.cut)
      period = period.to_s
      active = active_ledgers_at(cut)
      ledger = active[period]
      ledgers = ledger ? [ledger] : []

      lines = build_lines(ledgers)
      corrections, waivers, pending, correction_details, waiver_details =
        applicable_overrides(period, active, lines, cut)
      adjustments, blocked, adjustment_details =
        applicable_adjustments(period, active, lines, cut)

      Statement.new(
        period: period,
        cut: cut,
        ledger_versions: ledgers,
        lines: lines.values,
        pending: pending,
        applied_corrections: corrections,
        applied_waivers: waivers,
        applied_adjustments: adjustments,
        blocked_adjustments: blocked,
        correction_details: correction_details,
        waiver_details: waiver_details,
        adjustment_details: adjustment_details,
      )
    end

    # Issues (locks) the current recomputation as an official monthly
    # statement. Reissuing the same cut is a no-op.
    def issue(period, cut: self.cut)
      result = statement(period, cut: cut)
      if result.missing?
        raise IncompleteImport, "#{period} has no signed base ledger at cut #{cut}"
      end
      unless @issued.any? { |issued| issued.id == result.id }
        @issued << result
      end
      result
    end

    def reopen(statement_id)
      issued = @issued.find { |candidate| candidate.id == statement_id }
      raise UnknownStatement, "unknown statement #{statement_id}" unless issued

      statement(issued.period, cut: issued.cut)
    end

    # Daily old-account ledger for one date inside an approved month.
    #
    # A monthly statement must have been issued ready before any daily ledger
    # for that month may be released.
    def daily(period, date, cut: self.cut)
      period = period.to_s
      approved = @issued.select { |issued| issued.period == period }
      if approved.empty?
        raise MonthNotApproved, "#{period} has not been approved"
      end

      latest = approved.max_by(&:cut)
      unless latest.ready?
        raise MonthNotApproved,
              "#{period} approval still has pending #{latest.pending_amount}"
      end
      unless latest.cut <= cut
        raise MonthNotApproved,
              "#{period} approval at cut #{latest.cut} is after #{cut}"
      end

      # A later correction, waiver or ledger replacement for the same month
      # invalidates the earlier approval until it is issued again.
      current = statement(period, cut: cut)
      unless current.ready? && same_issue?(current, latest)
        raise MonthNotApproved,
              "#{period} approval is stale; issue a fresh statement first"
      end
      unless date.to_s.start_with?(period.to_s)
        raise MonthNotApproved, "date #{date} is outside #{period}"
      end

      monthly = statement(period, cut: latest.cut)
      lines = monthly.lines.select do |line|
        line[:occurred_on].to_s == date.to_s
      end
      DailyLedger.new(
        period: period,
        date: date,
        cut: latest.cut,
        lines: lines,
        pending_amount: monthly.pending_amount,
      )
    end

    # Latest detail trace at a cut: tax profile by ledger edition, all lines,
    # and exactly which corrections/waivers/adjustments were applied.
    def trace(period, cut: self.cut)
      statement(period, cut: cut).trace
    end

    # Minimal recovery verification: reads only the adjustment's two concrete
    # line references and the batch's own signed total. Every read is tagged in
    # the audit; unrelated periods are never enumerated.
    def verify_recovery(batch, adjustment: nil)
      batch = coerce_batch(batch)
      state = @staged[batch.id]
      if state
        ledgers = state[:ledgers]
      else
        ledgers = committed_batch_ledgers(batch.id)
        if ledgers.empty?
          raise IncompleteImport,
                "batch #{batch.id} is neither staged nor committed"
        end
      end

      @audit.record(kind: :batch_total, period: :batch, key: batch.id)
      total = batch_total_of(ledgers)
      if batch.signed_total.nil?
        raise AuditMismatch, "batch #{batch.id} has no signed total"
      end
      unless total == batch.signed_total
        raise AuditMismatch,
              "batch #{batch.id} recovered total #{total} != " \
              "signed #{batch.signed_total}"
      end

      result = { batch_id: batch.id, batch_total: total }
      return result unless adjustment

      adjustment = find_adjustment(adjustment) if adjustment.is_a?(String)
      raise InvalidAdjustment, "unknown adjustment #{adjustment.inspect}" unless adjustment

      references = [
        [adjustment.source_period, adjustment.source_ledger_id,
         adjustment.source_sequence, adjustment.source_receipt_number],
        [adjustment.target_period, adjustment.target_ledger_id,
         adjustment.target_sequence, adjustment.target_receipt_number],
      ]
      result[:lines] = references.map do |period, ledger_id, sequence, receipt|
        @audit.record(kind: :line, period: period, key: sequence || receipt)
        find_staged_line(ledgers, period, ledger_id,
                         sequence: sequence, receipt_number: receipt)
      end
      result
    end

    private

    def event(type, payload, occurred_at = nil)
      Event.new(
        sequence: @events.size + 1,
        type: type,
        payload: payload,
        occurred_at: occurred_at,
      )
    end

    def coerce_batch(batch)
      return batch if batch.is_a?(Batch)

      Batch.new(**batch)
    end

    def coerce_ledger(ledger)
      return ledger if ledger.is_a?(LedgerVersion)

      LedgerVersion.new(**ledger)
    end

    def committed_batch?(batch_id)
      @events.any? do |event|
        event.type == :batch && event.payload[:batch].id == batch_id
      end
    end

    def committed_batch_ledgers(batch_id)
      event = @events.reverse.find do |candidate|
        candidate.type == :batch && candidate.payload[:batch].id == batch_id
      end
      event ? event.payload[:ledgers] : []
    end

    def committed_ledger?(key)
      @events.any? do |event|
        case event.type
        when :ledger
          event.payload.key == key
        when :batch
          event.payload[:ledgers].any? { |ledger| ledger.key == key }
        else
          false
        end
      end
    end

    def ensure_ledger_key_free!(key)
      return unless committed_ledger?(key)

      raise DuplicateLedger, "ledger #{key.inspect} is already signed"
    end

    def all_ledgers_at(cut)
      by_period = {}
      @events.each do |event|
        next if event.sequence > cut

        case event.type
        when :ledger
          ledger = event.payload
          (by_period[ledger.period] ||= []) << ledger
        when :batch
          event.payload[:ledgers].each do |ledger|
            (by_period[ledger.period] ||= []) << ledger
          end
        end
      end
      by_period
    end

    def active_ledgers_at(cut)
      all_ledgers_at(cut).each_with_object({}) do |(period, ledgers), active|
        active[period] = ledgers.last
      end
    end

    def find_correction(key)
      @events.reverse_each do |event|
        next unless event.type == :correction

        return event.payload if event.payload.key == key
      end
      nil
    end

    def find_waiver(key)
      @events.reverse_each do |event|
        next unless event.type == :waiver

        return event.payload if event.payload.key == key
      end
      nil
    end

    def find_adjustment(id)
      @events.reverse_each do |event|
        next unless event.type == :adjustment

        return event.payload if event.payload.id == id
      end
      nil
    end

    def build_lines(ledgers)
      lines = {}
      ledgers.each do |ledger|
        ledger.entries.each do |entry|
          lines[entry.sequence] = {
            sequence: entry.sequence,
            receipt_number: entry.receipt_number,
            ledger_id: ledger.id,
            ledger_period: ledger.period,
            tax_profile: ledger.tax_profile,
            amount_printed: entry.amount,
            net: entry.net(ledger.tax_profile),
            tax: entry.tax,
            gross: entry.net(ledger.tax_profile) + entry.tax,
            total: entry.total(ledger.tax_profile),
            occurred_on: entry.occurred_on,
            referenced: false,
            corrections: [],
            waivers: [],
            adjustments: [],
          }
        end
      end
      lines
    end

    def applicable_overrides(period, active, lines, cut)
      applied_corrections = []
      applied_waivers = []
      pending = []
      correction_details = []
      waiver_details = []

      @events.each do |event|
        next if event.sequence > cut

        case event.type
        when :correction
          correction = event.payload
          next unless correction.period == period

          ledger = ledger_for_reference(active, correction)
          if ledger.nil?
            reason = active[period] ? :superseded_ledger : :missing_ledger
            pending << pending_item(:correction, correction,
                                    reason, correction.pending_amount)
            next
          end

          begin
            sequence = correction.target_sequence(ledger)
          rescue InvalidCorrection
            pending << pending_item(:correction, correction,
                                    :unmatched_line, correction.pending_amount)
            next
          end

          line = lines[sequence]
          if line.nil?
            pending << pending_item(:correction, correction,
                                    :missing_line, correction.pending_amount)
            next
          end
          if correction.tax && correction.tax != line[:tax]
            raise TaxMismatch,
                  "correction #{correction.id} tax #{correction.tax} != " \
                  "signed ledger tax #{line[:tax]}"
          end
          if correction.original && correction.original != line[:amount_printed]
            raise OriginalAmountMismatch,
                  "correction #{correction.id} original #{correction.original} != " \
                  "signed original #{line[:amount_printed]}"
          end

          # The signed base-ledger tax is authoritative; a correction only
          # moves the net/amount column and never recalculates tax.
          corrected_net =
            if correction.net
              correction.net
            elsif line[:tax_profile] == :inclusive
              correction.amount - line[:tax]
            else
              correction.amount
            end
          line[:net] = corrected_net
          line[:gross] = line[:net] + line[:tax]
          line[:total] = tax_total(line)
          line[:referenced] = true
          line[:corrections] << correction.id
          applied_corrections << correction.id
          correction_details << {
            id: correction.id,
            sequence: sequence,
            receipt_number: line[:receipt_number],
            ledger_id: ledger.id,
            column: correction.net ? :net : :amount,
            amount: correction.amount || correction.net,
            original: correction.original,
            tax: line[:tax],
            corrected_net: line[:net],
          }

        when :waiver
          waiver = event.payload
          next unless waiver.period == period

          ledger = ledger_for_reference(active, waiver)
          if ledger.nil?
            reason = active[period] ? :superseded_ledger : :missing_ledger
            pending << pending_item(:waiver, waiver, reason, waiver.amount)
            next
          end

          begin
            sequence = waiver.target_sequence(ledger)
          rescue InvalidCorrection
            pending << pending_item(:waiver, waiver, :unmatched_line, waiver.amount)
            next
          end

          line = lines[sequence]
          if line.nil?
            pending << pending_item(:waiver, waiver, :missing_line, waiver.amount)
            next
          end

          waived = waiver.net.nil? ? line[:net] - waiver.reduction : waiver.net
          line[:net] = waived
          line[:gross] = line[:net] + line[:tax]
          line[:total] = tax_total(line)
          line[:referenced] = true
          line[:waivers] << waiver.id
          applied_waivers << waiver.id
          waiver_details << {
            id: waiver.id,
            sequence: sequence,
            receipt_number: line[:receipt_number],
            ledger_id: ledger.id,
            net: waiver.net,
            reduction: waiver.reduction,
            tax: line[:tax],
            corrected_net: line[:net],
          }
        end
      end

      [applied_corrections, applied_waivers, pending,
       correction_details, waiver_details]
    end

    def applicable_adjustments(period, active, lines, cut)
      applied = []
      blocked = []
      adjustment_details = []

      @events.each do |event|
        next if event.sequence > cut
        next unless event.type == :adjustment

        adjustment = event.payload
        next unless adjustment.periods.include?(period)

        readiness = adjustment_readiness(period, adjustment, active, cut)
        unless readiness[:ready]
          blocked << { id: adjustment.id, reason: readiness[:reason] }
          next
        end

        line = lines[readiness[:sequence]]
        if line.nil?
          blocked << { id: adjustment.id, reason: :missing_line }
          next
        end

        delta =
          if period == adjustment.source_period
            -adjustment.deduct
          else
            adjustment.add
          end
        line[:net] = line[:net] + delta
        line[:gross] = line[:net] + line[:tax]
        line[:total] = tax_total(line)
        line[:referenced] = true
        line[:adjustments] << adjustment.id
        applied << adjustment.id
        adjustment_details << {
          id: adjustment.id,
          side: period == adjustment.source_period ? :source : :target,
          sequence: readiness[:sequence],
          net_delta: delta,
          deduct: adjustment.deduct,
          add: adjustment.add,
        }
      end

      [applied, blocked, adjustment_details]
    end

    # An adjustment is ready only when both cited editions are the currently
    # active ones and the source period has no pending correction or waiver.
    # Until then neither period applies it, so an early July issue remains its
    # own draft and June keeps its pending amount explicit.
    def adjustment_readiness(period, adjustment, active, cut)
      source = active[adjustment.source_period]
      target = active[adjustment.target_period]
      return { ready: false, reason: :missing_ledger } unless source && target
      unless source.id == adjustment.source_ledger_id &&
             target.id == adjustment.target_ledger_id
        return { ready: false, reason: :inactive_ledger }
      end

      source_lines = build_lines([source])
      _corrections, _waivers, pending =
        applicable_overrides(adjustment.source_period, active, source_lines, cut)
      unless pending.empty?
        return { ready: false, reason: :source_pending }
      end

      if period == adjustment.source_period
        sequence = reference_sequence(
          source, adjustment.source_sequence, adjustment.source_receipt_number
        )
      else
        sequence = reference_sequence(
          target, adjustment.target_sequence, adjustment.target_receipt_number
        )
      end

      if sequence.nil?
        return { ready: false, reason: :unmatched_line }
      end

      { ready: true, sequence: sequence }
    end

    def reference_sequence(ledger, sequence, receipt_number)
      if sequence
        entry = ledger.entry_at(sequence)
        return nil unless entry
        return nil if receipt_number && entry.receipt_number != receipt_number

        return sequence
      end

      candidates = ledger.entries.select do |entry|
        entry.receipt_number == receipt_number
      end
      return nil unless candidates.size == 1

      candidates.first.sequence
    end

    def ledger_for_reference(active, reference)
      current = active[reference.period]
      return nil unless current
      return current if current.id == reference.ledger_id

      nil
    end

    def same_issue?(statement, issued)
      statement.to_h.reject { |key, _value| [:id, :cut].include?(key) } ==
        issued.to_h.reject { |key, _value| [:id, :cut].include?(key) }
    end

    def tax_total(line)
      line[:tax_profile] == :inclusive ? line[:gross] : line[:net]
    end

    def pending_item(kind, item, reason, amount)
      {
        kind: kind,
        id: item.id,
        period: item.period,
        ledger_id: item.ledger_id,
        sequence: item.sequence,
        receipt_number: item.receipt_number,
        reason: reason,
        amount: amount,
      }
    end

    def batch_total_of(ledgers)
      ledgers.inject(Amount.zero) { |sum, ledger| sum + ledger.signed_total }
    end

    def find_staged_line(ledgers, period, ledger_id, sequence: nil,
                         receipt_number: nil)
      ledger = ledgers.find do |candidate|
        candidate.period == period && candidate.id == ledger_id
      end
      return nil unless ledger

      if sequence
        ledger.entry_at(sequence)
      else
        candidates = ledger.entries.select do |entry|
          entry.receipt_number == receipt_number
        end
        candidates.size == 1 ? candidates.first : nil
      end
    end
  end
end
