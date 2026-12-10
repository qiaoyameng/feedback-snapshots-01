# frozen_string_literal: true

module InventoryFetch
  # Picks the requests for one batch within its physical-request budget and
  # reports exactly which requirements remain uncovered.
  #
  # A batch declares candidate units. A unit carries requirements and declares
  # which ones sending it actually proves. That is where both traps live:
  #
  # - splitting vendor a's intersection into single-category questions carries
  #   the categories but does not prove the original intersection, so such a
  #   unit is rejected, not counted as coverage.
  # - a unit that carries two business filters while an older receipt declared
  #   only one of them leaves the other uncovered; coverage is tracked per
  #   requirement, never per request.
  #
  # Selection is fewest-requests-first, and a requirement is never counted
  # twice.
  class Planner
    Candidate = Struct.new(:vendor, :unit, :proves, :reason, :cost, keyword_init: true) do
      def effective?
        proves.any?
      end

      def to_h
        {
          'vendor' => vendor,
          'requirement_ids' => unit.ids,
          'proves_requirement_ids' => proves.map(&:id),
          'groups' => unit.groups,
          'cost' => cost,
          'reason' => reason
        }
      end
    end

    Plan = Struct.new(:batch, :budget, :requests, :precovered, :covered, :missing, :missing_groups,
                      :equivalent_groups, :rejected, :notes, keyword_init: true) do
      def cost
        requests.sum(&:cost)
      end

      def complete?
        missing.empty? && missing_groups.empty?
      end

      def newly_covered
        covered - precovered
      end

      def to_h
        {
          'batch' => batch,
          'budget' => budget,
          'cost' => cost,
          'complete' => complete?,
          'requests' => requests.map(&:to_h),
          'preexisting_covered_requirement_ids' => precovered.map(&:id),
          'newly_covered_requirement_ids' => newly_covered.map(&:id),
          'covered_requirement_ids' => covered.map(&:id),
          'missing_requirement_ids' => missing.map(&:id),
          'missing_groups' => missing_groups,
          'equivalent_groups' => equivalent_groups.map { |group| group.map(&:id) },
          'rejected' => rejected,
          'notes' => notes
        }
      end
    end

    def initialize(manifest, receipts: [])
      @manifest = manifest
      @receipts = receipts
    end

    def plan(batch_id)
      batch = @manifest.batch(batch_id)
      raise ArgumentError, "unknown batch #{batch_id.inspect}" unless batch

      requirements = @manifest.requirements_for_batch(batch_id)
      budget = batch['budget']
      notes = []
      covered, missing = coverage(requirements)
      candidates = candidates_for(batch, missing, requirements)
      rejected = candidates.reject(&:effective?).map do |candidate|
        {
          'vendor' => candidate.vendor,
          'requirement_ids' => candidate.unit.ids,
          'reason' => "#{candidate.reason} (carries the requirement but does not prove it)"
        }
      end
      chosen = choose(candidates.select(&:effective?), covered, budget, notes)
      covered_requirements = covered + chosen.flat_map(&:proves)
      still_missing = requirements - covered_requirements
      missing_groups = still_missing.flat_map(&:groups)

      Plan.new(
        batch: batch_id,
        budget: budget,
        requests: chosen,
        precovered: covered,
        covered: covered_requirements,
        missing: still_missing,
        missing_groups: missing_groups,
        equivalent_groups: requirements.group_by(&:signature).values.select { |group| group.length > 1 },
        rejected: rejected,
        notes: notes
      )
    end

    # What it would look like if a vendor a intersection were split into one
    # request per category. Nothing is executed. This is the "two-slot" trap:
    # the two split questions consume both slots, so the vendor c pair never
    # runs, and the split requests still do not prove the intersection.
    def forced_split(batch_id)
      batch = @manifest.batch(batch_id)
      units = @manifest.units_for_batch(batch)
      requests = []
      split_targets = []

      units.each do |unit|
        intersect = unit.requirements.select do |requirement|
          requirement.vendor == 'a' && requirement.categories.length > 1 && unit.proves_requirement_ids.include?(requirement.id)
        end
        if intersect.empty?
          requests << { 'vendor' => unit.vendor, 'requirement_ids' => unit.ids,
                        'proves_requirement_ids' => unit.proves_requirement_ids, 'cost' => unit.cost }
          next
        end

        intersect.each do |requirement|
          split_targets << requirement.id
          requirement.categories.each do |category|
            requests << {
              'vendor' => 'a',
              'requirement_ids' => ["#{requirement.id}/#{category}"],
              'asks_categories' => [category],
              'proves_requirement_ids' => [],
              'cost' => 1
            }
          end
        end
      end

      budget = batch['budget']
      funded = []
      spent = 0
      requests.each do |request|
        break if budget && spent + request['cost'] > budget

        funded << request
        spent += request['cost']
      end
      skipped = requests - funded
      proven = funded.flat_map { |request| request['proves_requirement_ids'] }
      {
        'requests' => requests,
        'cost' => requests.sum { |request| request['cost'] },
        'budget' => budget,
        'funded' => funded.map { |request| request['requirement_ids'] },
        'not_executed' => skipped.map { |request| request['requirement_ids'] },
        'uncovered_requirement_ids' => (split_targets + skipped.flat_map { |request| request['requirement_ids'] } -
                                        proven).uniq,
        'reason' => 'each split asks a narrower question, consumes a slot, and still does not prove the original intersection; the vendor c pair is left without a slot'
      }
    end

    private

    def coverage(requirements)
      set = CoverageSet.new(@receipts)
      requirements.partition { |requirement| set.covered?(requirement) }
    end

    def candidates_for(batch, missing, requirements)
      @manifest.units_for_batch(batch).map do |unit|
        proves_ids = Array(unit.proves_requirement_ids).map(&:to_s)
        proves = requirements.select do |requirement|
          proves_ids.include?(requirement.id) && missing.include?(requirement)
        end
        Candidate.new(vendor: unit.vendor, unit: unit, proves: proves, reason: unit.reason, cost: unit.cost || 1)
      end
    end

    # Fewest requests first; a requirement is never charged to two units.
    def choose(candidates, already_covered, budget, notes)
      remaining = candidates.dup
      chosen = []
      used = already_covered.dup
      spent = 0

      loop do
        ranked = remaining.sort_by { |candidate| [candidate.cost, -candidate.proves.length] }
        candidate = ranked.find do |item|
          next false if budget && spent + item.cost > budget

          item.proves.any? { |requirement| !used.include?(requirement) }
        end
        break unless candidate

        chosen << candidate
        spent += candidate.cost
        used |= candidate.proves
        remaining.delete(candidate)
      end

      if budget && spent >= budget && remaining.any? do |item|
           item.proves.any? { |requirement| !used.include?(requirement) }
         end
        notes << "budget #{budget} exhausted with #{remaining.length} candidate(s) still able to prove uncovered requirements"
      end
      chosen
    end
  end
end
