# frozen_string_literal: true

require_relative "amount"
require_relative "errors"

class CSV
  class Ledger
    # A single receipt line as printed in one signed base ledger (底账).
    #
    # +amount+ is the printed amount column. For an :exclusive ledger it is
    # net; for an :inclusive ledger it already contains tax. Statements expose
    # canonical net, tax, the edition-basis total, and gross (net + tax).
    class Entry
      attr_reader :sequence, :receipt_number, :amount, :tax, :occurred_on

      def initialize(sequence:, receipt_number:, amount:, tax: 0,
                     occurred_on: nil)
        @sequence = sequence
        @receipt_number = receipt_number
        @amount = Amount.parse(amount)
        @tax = Amount.parse(tax)
        @occurred_on = occurred_on
        freeze
      end

      def net(tax_profile)
        case tax_profile
        when :exclusive
          @amount
        when :inclusive
          @amount - @tax
        else
          raise Error, "unknown tax profile: #{tax_profile.inspect}"
        end
      end

      # Printed basis total for this edition: tax-exclusive editions total
      # net only; inclusive editions total the amount that already contains
      # tax.
      def total(tax_profile)
        tax_profile == :inclusive ? @amount : net(tax_profile)
      end

      def gross(tax_profile)
        net(tax_profile) + @tax
      end

      def to_h
        {
          sequence: @sequence,
          receipt_number: @receipt_number,
          amount: @amount,
          tax: @tax,
          occurred_on: @occurred_on,
        }
      end
    end

    # An immutable, signed edition of one monthly base ledger.
    #
    # Entries are keyed by +sequence+ inside the edition. Receipt numbers may
    # be reused in another period or even inside one period, so they are never
    # used as a global key.
    class LedgerVersion
      attr_reader :id, :period, :tax_profile, :signed_total, :entries,
                  :batch_id, :signature

      def initialize(id:, period:, tax_profile:, signed_total:,
                     entries:, batch_id: nil, signature: nil)
        @id = id
        @period = period.to_s
        @tax_profile = normalize_tax_profile(tax_profile)
        @signed_total = Amount.parse(signed_total)
        @entries = entries.map { |entry| coerce_entry(entry) }.freeze
        @batch_id = batch_id
        @signature = signature
        validate!
        freeze
      end

      def key
        [@period, @id]
      end

      def entry_at(sequence)
        @entries.find { |entry| entry.sequence == sequence }
      end

      def line_total
        @entries.inject(Amount.zero) { |sum, entry| sum + entry.amount }
      end

      def tax_total
        @entries.inject(Amount.zero) { |sum, entry| sum + entry.tax }
      end

      def to_h
        {
          id: @id,
          period: @period,
          tax_profile: @tax_profile,
          signed_total: @signed_total,
          entries: @entries,
        }
      end

      private

      def normalize_tax_profile(value)
        profile = value.respond_to?(:to_sym) ? value.to_sym : value
        unless [:exclusive, :inclusive].include?(profile)
          raise Error, "unknown tax profile: #{value.inspect}"
        end

        profile
      end

      def coerce_entry(entry)
        return entry if entry.is_a?(Entry)

        Entry.new(**entry)
      end

      def validate!
        sequences = @entries.map(&:sequence)
        unless sequences.uniq.size == sequences.size
          raise DuplicateEntry, "duplicate sequence in ledger #{@id}"
        end

        unless line_total == @signed_total
          raise SignedTotalMismatch,
                "ledger #{@id} total #{line_total} != signed #{@signed_total}"
        end
      end
    end

    # A correction (勘误) replaces an original line amount in one explicit
    # ledger edition with the receivable amount.
    #
    # +amount+ replaces the printed amount column of that edition and is
    # interpreted by its tax profile: net in an :exclusive edition, gross in an
    # :inclusive edition. Alternatively +net+ replaces the net column directly.
    # Tax is never recalculated: the tax signed in the cited base ledger stays
    # authoritative, and an explicit +tax+ is only a control value that must
    # agree with it.
    #
    # Corrections may arrive before the edition they cite. They are parked as
    # pending until that exact edition is signed.
    class Correction
      attr_reader :id, :period, :ledger_id, :sequence, :receipt_number,
                  :amount, :net, :tax, :original

      def initialize(id:, period:, ledger_id:, amount: nil, net: nil,
                     sequence: nil, receipt_number: nil, tax: nil,
                     original: nil)
        if sequence.nil? && receipt_number.nil?
          raise InvalidCorrection,
                "correction #{id} must give sequence or receipt number"
        end
        if [amount, net].compact.size != 1
          raise InvalidCorrection,
                "correction #{id} must give exactly one of amount or net"
        end

        @id = id
        @period = period.to_s
        @ledger_id = ledger_id
        @sequence = sequence
        @receipt_number = receipt_number
        @amount = amount.nil? ? nil : Amount.parse(amount)
        @net = net.nil? ? nil : Amount.parse(net)
        @tax = tax.nil? ? nil : Amount.parse(tax)
        @original = original.nil? ? nil : Amount.parse(original)
        freeze
      end

      def key
        [:correction, @period, @id]
      end

      def same_payload?(other)
        other.is_a?(Correction) &&
          @period == other.period &&
          @ledger_id == other.ledger_id &&
          @sequence == other.sequence &&
          @receipt_number == other.receipt_number &&
          @amount == other.amount &&
          @net == other.net &&
          @tax == other.tax &&
          @original == other.original
      end

      def pending_amount
        @net || @amount
      end

      def target_sequence(ledger)
        candidates =
          if @sequence
            [ledger.entry_at(@sequence)].compact
          else
            ledger.entries.select do |entry|
              entry.receipt_number == @receipt_number
            end
          end

        if @sequence && @receipt_number
          candidates = candidates.select do |entry|
            entry.receipt_number == @receipt_number
          end
        end

        if candidates.empty?
          raise InvalidCorrection,
                "correction #{@id} does not match a line in #{ledger.id}"
        end
        if candidates.size > 1
          raise InvalidCorrection,
                "correction #{@id} is ambiguous in #{ledger.id}; " \
                "give sequence explicitly"
        end

        candidates.first.sequence
      end
    end

    # A waiver (减免) changes net only. It never carries or overwrites tax;
    # the tax confirmed by the cited ledger remains authoritative.
    class Waiver
      attr_reader :id, :period, :ledger_id, :sequence, :receipt_number,
                  :net, :reduction

      def initialize(id:, period:, ledger_id:, net: nil, reduction: nil,
                     sequence: nil, receipt_number: nil)
        if sequence.nil? && receipt_number.nil?
          raise InvalidCorrection,
                "waiver #{id} must give sequence or receipt number"
        end
        if net.nil? == reduction.nil?
          raise InvalidCorrection,
                "waiver #{id} must give exactly one of net or reduction"
        end

        @id = id
        @period = period.to_s
        @ledger_id = ledger_id
        @sequence = sequence
        @receipt_number = receipt_number
        @net = net.nil? ? nil : Amount.parse(net)
        @reduction = reduction.nil? ? nil : Amount.parse(reduction)
        freeze
      end

      def key
        [:waiver, @period, @id]
      end

      def same_payload?(other)
        other.is_a?(Waiver) &&
          @period == other.period &&
          @ledger_id == other.ledger_id &&
          @sequence == other.sequence &&
          @receipt_number == other.receipt_number &&
          @net == other.net &&
          @reduction == other.reduction
      end

      def amount
        @reduction || @net
      end

      def target_sequence(ledger)
        candidates =
          if @sequence
            [ledger.entry_at(@sequence)].compact
          else
            ledger.entries.select do |entry|
              entry.receipt_number == @receipt_number
            end
          end

        if @sequence && @receipt_number
          candidates = candidates.select do |entry|
            entry.receipt_number == @receipt_number
          end
        end

        if candidates.empty?
          raise InvalidCorrection,
                "waiver #{@id} does not match a line in #{ledger.id}"
        end
        if candidates.size > 1
          raise InvalidCorrection,
                "waiver #{@id} is ambiguous in #{ledger.id}; " \
                "give sequence explicitly"
        end

        candidates.first.sequence
      end
    end

    # A signed month-end cross-period adjustment (跨期调账).
    #
    # It may replace exactly one line reference in one source period and
    # exactly one line reference in one target period. The source net
    # deduction and destination net addition must be equal. Tax on either line
    # is left untouched. The adjustment is held back from both statements until
    # both cited editions are signed and the source period has no unresolved
    # correction or waiver.
    class Adjustment
      attr_reader :id, :source_period, :target_period,
                  :source_ledger_id, :target_ledger_id,
                  :source_sequence, :target_sequence,
                  :source_receipt_number, :target_receipt_number,
                  :deduct, :add, :batch_id

      def initialize(id:, source_period:, target_period:,
                     source_ledger_id:, target_ledger_id:,
                     deduct:, add:,
                     source_sequence: nil, target_sequence: nil,
                     source_receipt_number: nil,
                     target_receipt_number: nil, batch_id: nil)
        if source_period.to_s == target_period.to_s
          raise InvalidAdjustment, "adjustment #{id} is not cross-period"
        end

        @id = id
        @source_period = source_period.to_s
        @target_period = target_period.to_s
        @source_ledger_id = source_ledger_id
        @target_ledger_id = target_ledger_id
        @source_sequence = source_sequence
        @target_sequence = target_sequence
        @source_receipt_number = source_receipt_number
        @target_receipt_number = target_receipt_number
        @deduct = Amount.parse(deduct)
        @add = Amount.parse(add)
        @batch_id = batch_id

        unless @deduct == @add
          raise InvalidAdjustment,
                "adjustment #{id} deduct #{@deduct} != add #{@add}"
        end

        if @source_sequence.nil? && @source_receipt_number.nil?
          raise InvalidAdjustment,
                "adjustment #{id} must select one source reference"
        end
        if @target_sequence.nil? && @target_receipt_number.nil?
          raise InvalidAdjustment,
                "adjustment #{id} must select one target reference"
        end

        freeze
      end

      def amount
        @deduct
      end

      def key
        @id
      end

      def source_key
        [@source_period, @source_ledger_id, @source_sequence]
      end

      def target_key
        [@target_period, @target_ledger_id, @target_sequence]
      end

      def periods
        [@source_period, @target_period]
      end
    end

    # A batch is the only unit allowed to make two new periods visible
    # together. Ledgers and statements are staged first; committing the batch
    # writes one journal event, so readers can never observe just one side.
    class Batch
      attr_reader :id, :expected_periods, :signed_total, :signature,
                  :ledger_keys

      def initialize(id:, expected_periods: [], signed_total: nil,
                     signature: nil, ledger_keys: [])
        @id = id
        @expected_periods = expected_periods.map(&:to_s).sort.freeze
        if @expected_periods.uniq.size != @expected_periods.size
          raise IncompleteImport, "batch #{id} repeats an expected period"
        end
        @signed_total = signed_total.nil? ? nil : Amount.parse(signed_total)
        @signature = signature
        @ledger_keys = ledger_keys.freeze
        freeze
      end

      def count
        @expected_periods.size
      end
    end

    # An immutable issue of one monthly statement at one journal cut.
    class Statement
      attr_reader :id, :period, :cut, :status, :ledger_versions, :lines,
                  :line_count, :referenced_line_count, :receipt_numbers,
                  :net, :tax, :total, :gross, :pending, :pending_amount,
                  :applied_corrections, :applied_waivers,
                  :applied_adjustments, :blocked_adjustments,
                  :correction_details, :waiver_details, :adjustment_details,
                  :tax_profiles

      def initialize(period:, cut:, ledger_versions:, lines:, pending:,
                     applied_corrections:, applied_waivers:,
                     applied_adjustments:, blocked_adjustments:,
                     correction_details: [], waiver_details: [],
                     adjustment_details: [])
        @period = period.to_s
        @cut = cut
        @status = if pending.empty?
                    ledger_versions.empty? ? :missing : :ready
                  else
                    :pending
                  end
        @ledger_versions = ledger_versions.freeze
        @lines = lines.map { |line| line.freeze }.freeze
        @pending = pending.freeze
        @applied_corrections = applied_corrections.freeze
        @applied_waivers = applied_waivers.freeze
        @applied_adjustments = applied_adjustments.freeze
        @blocked_adjustments = blocked_adjustments.freeze
        @correction_details = correction_details.freeze
        @waiver_details = waiver_details.freeze
        @adjustment_details = adjustment_details.freeze
        @line_count = @lines.size
        @receipt_numbers = @lines.map { |line| line[:receipt_number] }.freeze
        @referenced_line_count = @lines.count { |line| line[:referenced] }
        @net = sum(:net)
        @tax = sum(:tax)
        @total = sum(:total)
        @gross = sum(:gross)
        @pending_amount = @pending.inject(Amount.zero) do |total, item|
          total + Amount.parse(item[:amount])
        end
        @tax_profiles = @ledger_versions.map(&:tax_profile).uniq.freeze
        @id = "#{@period}@#{@cut}"
        freeze
      end

      def pending?
        @status == :pending
      end

      def missing?
        @status == :missing
      end

      def ready?
        @status == :ready
      end

      def line(sequence)
        @lines.find { |line| line[:sequence] == sequence }
      end

      def trace
        {
          id: @id,
          period: @period,
          cut: @cut,
          status: @status,
          tax_profiles: @tax_profiles,
          ledgers: @ledger_versions.map do |ledger|
            {
              id: ledger.id,
              period: ledger.period,
              tax_profile: ledger.tax_profile,
              signed_total: ledger.signed_total,
              batch_id: ledger.batch_id,
            }
          end,
          lines: @lines,
          pending: @pending,
          applied_corrections: @applied_corrections,
          applied_waivers: @applied_waivers,
          applied_adjustments: @applied_adjustments,
          correction_details: @correction_details,
          waiver_details: @waiver_details,
          adjustment_details: @adjustment_details,
        }
      end

      def to_h
        {
          id: @id,
          period: @period,
          cut: @cut,
          status: @status,
          ledger_versions: @ledger_versions.map(&:key),
          line_count: @line_count,
          referenced_line_count: @referenced_line_count,
          net: @net,
          tax: @tax,
          total: @total,
          gross: @gross,
          pending_amount: @pending_amount,
          pending: @pending,
          applied_corrections: @applied_corrections,
          applied_waivers: @applied_waivers,
          applied_adjustments: @applied_adjustments,
          blocked_adjustments: @blocked_adjustments,
          correction_details: @correction_details,
          waiver_details: @waiver_details,
          adjustment_details: @adjustment_details,
        }
      end

      private

      def sum(key)
        @lines.inject(Amount.zero) { |total, line| total + line[key] }
      end
    end

    class DailyLedger
      attr_reader :period, :date, :cut, :lines, :net, :tax, :total, :gross,
                  :pending_amount

      def initialize(period:, date:, cut:, lines:, pending_amount:)
        @period = period.to_s
        @date = date
        @cut = cut
        @lines = lines.freeze
        @net = @lines.inject(Amount.zero) { |sum, line| sum + line[:net] }
        @tax = @lines.inject(Amount.zero) { |sum, line| sum + line[:tax] }
        @total = @lines.inject(Amount.zero) { |sum, line| sum + line[:total] }
        @gross = @lines.inject(Amount.zero) { |sum, line| sum + line[:gross] }
        @pending_amount = pending_amount
        freeze
      end

      def to_h
        {
          period: @period,
          date: @date,
          cut: @cut,
          line_count: @lines.size,
          net: @net,
          tax: @tax,
          total: @total,
          gross: @gross,
          pending_amount: @pending_amount,
        }
      end
    end

    # Records reads performed by explicit verification operations. Normal
    # statement recomputation is intentionally not recorded here.
    class Audit
      def initialize
        @reads = []
      end

      def record(kind:, period:, key:)
        @reads << { kind: kind, period: period, key: key }
        nil
      end

      def reads
        @reads.dup
      end

      def reads_for(period)
        @reads.count { |read| read[:period] == period }
      end

      def kinds_for(period)
        @reads.select { |read| read[:period] == period }.map { |read| read[:kind] }
      end

      def periods
        @reads.map { |read| read[:period] }.uniq
      end

      def to_h
        @reads.each_with_object({}) do |read, counts|
          counts[read[:period]] = counts.fetch(read[:period], 0) + 1
        end
      end
    end
  end
end
