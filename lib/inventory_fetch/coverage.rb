# frozen_string_literal: true

module InventoryFetch
  # Decides whether a receipt's *sent* parameters prove a requirement.
  #
  # The declaration a cache carries is metadata, not proof. What counts is:
  #   1. the request line actually sent satisfies the requirement's semantics
  #   2. the response is usable for that requirement
  #
  #   a  sent categories must equal the requirement's intersection list.
  #      A request for {x,y} does not prove the narrower filter {x}.
  #   b  sent categories must contain every requirement category. A union
  #      request for {x,y} does return every x, so it does prove {x}.
  #   c  sent categories/dates zip by position; a pair must land on a distinct
  #      slot with the same category and the same date. A category past the end
  #      of the date array means "unsent", distinct from "".
  #
  # Response usability:
  #   a/b  a 200 with a parseable items array; the sent params already
  #        establish which set was asked for.
  #   c    the pair's group must be reported by the response (served_groups or
  #        an item's groups). That is what detects a silently dropped pair.
  class Coverage
    Result = Struct.new(:requirement, :covered, :proven, :reported, :missing_groups,
                        :reasons, :declared, keyword_init: true) do
      def covered?
        covered
      end
    end

    def initialize(receipt)
      @receipt = receipt
    end

    def params
      @receipt.params
    end

    def declared?(requirement)
      (@receipt.requirement_ids.map(&:to_s) + Array(@receipt.repair_for).map(&:to_s))
        .include?(requirement.id.to_s)
    end

    def parsed?
      !@receipt.payload.nil?
    end

    def served_groups
      @receipt.declared_served_groups | @receipt.records.flat_map { |item| Array(item['groups']).map(&:to_s) }
    end

    def evaluate(requirement)
      return skipped(requirement, 'vendor mismatch') unless requirement.vendor == @receipt.vendor

      # A receipt is usable only for the filters it declared. A stale cache
      # whose body happens to include items for another filter never claimed
      # those items are complete for it, so it cannot prove that filter.
      return skipped(requirement, 'receipt does not declare this filter') unless declared?(requirement)

      proven, reasons = send("prove_#{requirement.vendor}", requirement)
      reported = send("reported_#{requirement.vendor}", requirement, proven)
      covered = proven & reported
      missing = requirement.groups - covered
      reasons = reasons.dup
      missing.each do |group|
        reasons << "response does not report group #{group}" unless reported.include?(group)
      end

      Result.new(requirement: requirement, covered: missing.empty?, proven: proven, reported: reported,
                 missing_groups: missing, reasons: reasons, declared: declared?(requirement))
    end

    private

    def prove_a(requirement)
      sent = Wire.values_for(params, 'category', include_bare: true).sort
      expected = requirement.categories.sort
      if sent == expected
        [requirement.groups, ["sent #{sent.inspect} equals intersection #{expected.inspect}"]]
      else
        [[], ["sent #{sent.inspect} does not equal intersection #{expected.inspect}"]]
      end
    end

    def prove_b(requirement)
      sent = Wire.values_for(params, 'category', include_bare: true)
      missing = requirement.categories - sent
      if missing.empty?
        [requirement.groups, ["sent #{sent.inspect} contains #{requirement.categories.inspect}"]]
      else
        [[], ["sent #{sent.inspect} misses #{missing.inspect}"]]
      end
    end

    # Each sent position is consumed at most once, so a repeated category with
    # different dates cannot share a slot.
    def prove_c(requirement)
      categories = Wire.values_for(params, 'category', include_bare: true)
      dates = Wire.values_for(params, 'date', include_bare: true)
      slots = categories.each_with_index.map do |category, index|
        [index, category, index < dates.length ? dates[index] : Condition::UNSENT]
      end
      category, date = requirement.pair
      slot = slots.find do |_index, sent_category, sent_date|
        sent_category == category &&
          (date == Condition::UNSENT ? sent_date == Condition::UNSENT : sent_date == date)
      end

      if slot
        index, _sent_category, sent_date = slot
        shown = sent_date == Condition::UNSENT ? 'unsent' : sent_date.inspect
        [[requirement.groups.first], ["#{category}: position #{index} carries #{shown}"]]
      else
        same = slots.find { |_index, sent_category, _| sent_category == category }
        reason = if same
                   index, _sent_category, sent_date = same
                   shown = sent_date == Condition::UNSENT ? 'unsent' : sent_date.inspect
                   expected = date == Condition::UNSENT ? 'unsent' : date.inspect
                   "#{category}: expected #{expected} but position #{index} carries #{shown}"
                 else
                   "#{category}: category was not sent"
                 end
        [[], [reason]]
      end
    end

    def reported_a(requirement, proven)
      parsed? ? proven : []
    end

    def reported_b(requirement, proven)
      parsed? ? proven : []
    end

    def reported_c(_requirement, proven)
      proven & served_groups
    end

    def skipped(requirement, reason)
      Result.new(requirement: requirement, covered: false, proven: [], reported: [],
                 missing_groups: requirement.groups, reasons: [reason], declared: false)
    end
  end

  # Coverage across receipts, optionally restricted to one batch. A requirement
  # is complete when the union of covered groups from the receipts covers all
  # its groups.
  class CoverageSet
    def initialize(receipts)
      @receipts = receipts
    end

    def evaluate(requirement)
      covered = []
      reasons = []
      rows = []
      @receipts.each do |receipt|
        next unless receipt.vendor == requirement.vendor

        result = Coverage.new(receipt).evaluate(requirement)
        covered |= result.proven & result.reported
        reasons.concat(result.reasons)
        rows << result
      end
      missing = requirement.groups - covered
      Coverage::Result.new(
        requirement: requirement,
        covered: missing.empty?,
        proven: covered,
        reported: covered,
        missing_groups: missing,
        reasons: reasons,
        declared: rows.any?(&:declared)
      )
    end

    def covered?(requirement)
      evaluate(requirement).covered?
    end
  end
end
