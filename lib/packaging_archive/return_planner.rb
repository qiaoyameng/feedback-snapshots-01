# frozen_string_literal: true

require 'set'
require_relative 'catalog'
require_relative 'return_work_order'
require_relative 'reconciler'

module PackagingArchive
  # One chosen dock + packaging for a return line, with the exact pieces the
  # dock truly accepts.
  class LineAssignment
    attr_reader :line, :dock, :packaging, :unit, :quantity, :pieces

    def initialize(line:, dock:, packaging:, unit:, quantity:)
      @line = line
      @dock = dock
      @packaging = packaging
      @unit = unit.to_sym
      @quantity = Integer(quantity)
      @pieces = @unit == :case ? packaging.pieces_for(@quantity) : @quantity
      freeze
    end

    def site
      @line.site
    end

    def spec
      @line.spec
    end

    def matches_preference?
      preferred = @line.preferred_packaging
      return true if preferred.nil?
      return false unless @unit == preferred.unit

      preferred.piece? || @packaging.size == preferred.size
    end

    def to_h
      {
        line_id: @line.line_id,
        site: site,
        spec: spec,
        dock: @dock.name,
        unit: @unit,
        quantity: @quantity,
        pieces: @pieces,
        packaging: @packaging.to_h,
        source: @line.source.to_h,
      }
    end
  end

  # Solved outcome for one [site, spec] group. A conflict keeps the original
  # lines untouched and carries the true license conflict instead of a guess.
  class GroupPlan
    attr_reader :site, :spec, :assignments, :reason, :license_conflict

    def initialize(site:, spec:, assignments: [], reason: nil, license_conflict: nil)
      @site = site
      @spec = spec
      @assignments = assignments.freeze
      @reason = reason
      @license_conflict = license_conflict
      freeze
    end

    def feasible?
      @reason.nil?
    end

    def conflict?
      !feasible?
    end

    def cases_at(dock_name)
      @assignments.select { |assignment| assignment.dock.name == dock_name && assignment.unit == :case }
                  .sum(&:quantity)
    end

    def pieces_at(dock_name)
      @assignments.select { |assignment| assignment.dock.name == dock_name }.sum(&:pieces)
    end
  end

  class ReturnPlanner
    MAX_ENUMERATIONS = 200_000

    def initialize(catalog)
      @catalog = catalog
    end

    def plan(work_order)
      work_order.group_keys.map do |site, spec|
        plan_group(work_order, site, spec)
      end
    end

    # True acceptance counts at each dock across every feasible group.
    def dock_totals(plans)
      totals = Hash.new { |hash, name| hash[name] = { pieces: 0, cases: Hash.new(0) } }
      plans.select(&:feasible?).each do |plan|
        plan.assignments.each do |assignment|
          entry = totals[assignment.dock.name]
          entry[:pieces] += assignment.pieces
          entry[:cases][[assignment.site, assignment.spec]] += assignment.quantity if assignment.unit == :case
        end
      end
      totals
    end

    # The material on feasible plans must equal what the two docks truly take,
    # piece for piece. Sealed/conflicted groups are excluded, so they never
    # inflate the totals.
    def conservation_verified?(plans, work_order)
      feasible_groups = plans.select(&:feasible?).map { |plan| [plan.site, plan.spec] }.to_set
      issued = plans.select(&:feasible?).sum { |plan| plan.assignments.sum(&:pieces) }
      expected = work_order.lines.select { |line| feasible_groups.include?([line.site, line.spec]) }
                            .sum(&:pieces)
      issued == expected
    end

    private

    def plan_group(work_order, site, spec)
      lines = work_order.lines_for(site, spec)
      options_by_line = lines.map { |line| legal_options(line, work_order) }

      if options_by_line.any?(&:empty?)
        return conflict(site, spec, :no_accepting_dock,
                        scope_conflict(work_order.old_dock, site, spec, lines, options_by_line))
      end

      preferred_options = options_by_line.map { |options| options.select(&:matches_preference?) }
      if preferred_options.any?(&:empty?)
        return conflict(site, spec, :preference_unattainable,
                        scope_conflict(work_order.old_dock, site, spec, lines, options_by_line))
      end

      assignments = search(lines, preferred_options, work_order.old_dock, site, spec)
      return GroupPlan.new(site: site, spec: spec, assignments: assignments) unless assignments.nil?

      conflict(site, spec, :scope_unattainable,
               scope_conflict(work_order.old_dock, site, spec, lines, options_by_line))
    end

    def legal_options(line, work_order)
      [work_order.old_dock, work_order.new_dock].flat_map do |dock|
        begin
          _, packaging, = @catalog.resolve(
            site: line.site, spec: line.spec,
            on: nil, edition_id: dock.edition_id
          )
        rescue UnknownVersionError
          next []
        end
        next [] if packaging.nil?

        options = [LineAssignment.new(line: line, dock: dock, packaging: packaging,
                                      unit: :piece, quantity: line.pieces)]
        cases = PackagingArchive.whole_case_equivalent(line.pieces, packaging)
        unless cases.nil?
          options << LineAssignment.new(line: line, dock: dock, packaging: packaging,
                                        unit: :case, quantity: cases)
        end
        options
      end
    end

    def search(lines, preferred_options, old_dock, site, spec)
      combinations = preferred_options.map(&:length).reduce(1, :*)
      return greedy(lines, preferred_options, old_dock, site, spec) if combinations > MAX_ENUMERATIONS

      cartesian_product(preferred_options).find do |candidate|
        within_scope?(candidate, old_dock, site, spec)
      end
    end

    # Deterministic fallback for very large groups; only lines that cannot be
    # served from the new dock consume old-dock case scope.
    def greedy(lines, preferred_options, old_dock, site, spec)
      used_cases = 0
      chosen = lines.zip(preferred_options).map do |line, options|
        limit = old_dock.case_limit(site, spec)
        selection = options.find do |option|
          option.dock.name != old_dock.name || limit.nil? || used_cases + option.quantity <= limit
        end || options.first
        used_cases += selection.quantity if selection.dock.name == old_dock.name && selection.unit == :case
        selection
      end
      within_scope?(chosen, old_dock, site, spec) ? chosen : nil
    end

    def within_scope?(assignments, old_dock, site, spec)
      limit = old_dock.case_limit(site, spec)
      return true if limit.nil?

      assignments.select { |option| option.dock.name == old_dock.name && option.unit == :case }
                 .sum(&:quantity) <= limit
    end

    def cartesian_product(arrays)
      arrays[0].product(*arrays[1..])
    end

    # The true license conflict: how many whole cases the independently chosen
    # preferred packagings would push through the old dock versus its signed scope.
    def scope_conflict(old_dock, site, spec, lines, options_by_line)
      limit = old_dock.case_limit(site, spec)
      requested_cases = lines.zip(options_by_line).sum do |line, options|
        choice = options.find do |option|
          option.dock.name == old_dock.name && option.matches_preference? && option.unit == :case
        end
        choice&.quantity || 0
      end
      {
        dock: old_dock.name,
        edition: old_dock.edition_id,
        scope: limit,
        requested_cases: requested_cases,
        overflow: limit.nil? ? nil : [requested_cases - limit, 0].max,
      }
    end

    def conflict(site, spec, reason, license_conflict = nil)
      GroupPlan.new(site: site, spec: spec, reason: reason, license_conflict: license_conflict)
    end
  end
end
