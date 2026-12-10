# frozen_string_literal: true

require "date"

require_relative "accounting_partition"
require_relative "manifest_decision"
require_relative "page_result"
require_relative "../pending_reason"

module Reconciliation
  module Delivery
    # A shared delivery docket covering several pages from one supplier.
    #
    # The docket may only choose among three candidate heading-interpretation
    # versions. Each source page is first checked against its own actual
    # columns, issue date and quoted raw headings, and only versions that
    # pass every page may be selected: pages stay individually queryable even
    # when no common approved version exists, in which case the whole batch
    # is refused publication.
    class DeliveryManifest
      class CandidateLimitExceeded < StandardError; end

      MAX_CANDIDATES = 3

      attr_reader :manifest_id, :supplier_id, :candidate_version_ids,
                  :decisions

      def initialize(manifest_id:, supplier_id:, candidate_version_ids:, registry:)
        unless candidate_version_ids.uniq.size <= MAX_CANDIDATES
          raise CandidateLimitExceeded,
                "a docket carries at most #{MAX_CANDIDATES} candidate versions"
        end

        candidate_version_ids.each do |version_id|
          next if registry.supplier_of_version(version_id) == supplier_id

          raise ArgumentError,
                "candidate #{version_id} is not an approved version of " \
                "supplier #{supplier_id}"
        end

        @manifest_id = manifest_id.dup.freeze
        @supplier_id = supplier_id.dup.freeze
        @candidate_version_ids = candidate_version_ids.dup.freeze
        @registry = registry
        @pages = []
        @decisions = []
      end

      def add_page(page_id:, table:)
        unless table.supplier_id == @supplier_id
          raise ArgumentError,
                "page #{page_id} comes from supplier #{table.supplier_id}, " \
                "docket #{@manifest_id} is for #{@supplier_id}"
        end

        @pages << { page_id: page_id, table: table }
        self
      end

      # Evaluate without publishing. Every page keeps its own result, and the
      # batch is only publishable when one candidate version is approved for
      # every page.
      def evaluate(decided_at:)
        page_results = @pages.map { |page| check_page(page) }
        common = common_approved_versions(page_results)
        reason =
          if common.empty?
            "no common approved version across pages"
          elsif common.size > 1
            "multiple common approved versions; explicit choice required"
          end
        ManifestDecision.new(
          decision_id: decision_id_for(decided_at),
          manifest_id: @manifest_id,
          decided_at: decided_at,
          page_results: page_results,
          partitions: [],
          selected_version_id: common.size == 1 ? common.first : nil,
          reason: reason
        )
      end

      # Publish only when exactly one common approved version exists. With
      # zero, the batch is refused but both pages remain queryable. With more
      # than one, an explicit choice is required instead of silently picking.
      def publish(decided_at:)
        decision = evaluate(decided_at: decided_at)
        common = common_approved_versions(decision.page_results)
        return decision if common.empty?

        raise ArgumentError,
              "#{common.size} common approved versions; call publish_with" if
          common.size > 1

        build_decision(decision.page_results, common.first, decided_at, nil)
      end

      def publish_with(version_id, decided_at:, amends_decision_id: nil)
        unless @candidate_version_ids.include?(version_id)
          raise ArgumentError,
                "#{version_id} is not among the docket's three candidates"
        end

        page_results = @pages.map { |page| check_page(page) }
        unless page_results.all? { |result| result.allows?(version_id) }
          raise ArgumentError,
                "#{version_id} is not approved for every page of #{@manifest_id}"
        end

        build_decision(page_results, version_id, decided_at, amends_decision_id)
      end

      # Persist an evaluation (including a refused, unpublished one) so its
      # per-page approved interpretations remain the old summary on record.
      def record(decision)
        unless decision.manifest_id == @manifest_id
          raise ArgumentError, "decision belongs to another docket"
        end

        @decisions << decision
        decision
      end

      def latest_decision
        @decisions.last
      end

      def decision_history
        @decisions.dup
      end

      # Next-day re-sign. Only the supplied changed pages are rebuilt; every
      # other page keeps the sealed partition of the previous decision, so a
      # same-named column from another supplier can never take its slot. The
      # old decision and its summary stay in the history untouched.
      def amend(previous_decision_id:, changed_pages:, version_id:, decided_at:)
        previous = find_decision!(previous_decision_id)
        unless @candidate_version_ids.include?(version_id)
          raise ArgumentError,
                "#{version_id} is not among the docket's three candidates"
        end

        changed_pages.each do |page_id, table|
          unless table.supplier_id == @supplier_id
            raise ArgumentError,
                  "amendment page #{page_id} belongs to #{table.supplier_id}"
          end

          index = @pages.index { |page| page[:page_id] == page_id }
          raise ArgumentError, "unknown page #{page_id}" if index.nil?

          @pages[index] = { page_id: page_id, table: table }
        end

        page_results =
          @pages.map do |page|
            if changed_pages.key?(page[:page_id])
              check_page(page)
            else
              previous.page_result(page[:page_id])
            end
          end

        changed_results =
          page_results.select { |result| changed_pages.key?(result.page_id) }
        unless changed_results.all? { |result| result.allows?(version_id) }
          raise ArgumentError,
                "#{version_id} is not approved for every changed page"
        end

        version = @registry.find_version(version_id)
        partitions =
          @pages.map do |page|
            page_id = page[:page_id]
            if changed_pages.key?(page_id)
              build_partition(page, version)
            else
              previous_partition = previous.partition(page_id)
              if previous_partition
                previous_partition
              else
                retained = retained_version_for(previous.page_result(page_id))
                build_partition(page, @registry.find_version(retained))
              end
            end
          end

        decision =
          ManifestDecision.new(
            decision_id: decision_id_for(decided_at, amends: !previous_decision_id.nil?),
            manifest_id: @manifest_id,
            decided_at: decided_at,
            page_results: page_results,
            partitions: partitions,
            selected_version_id: version_id,
            amends_decision_id: previous_decision_id
          )
        @decisions << decision
        decision
      end

      private

      def find_decision!(decision_id)
        @decisions.find { |decision| decision.decision_id == decision_id } ||
          raise(ArgumentError, "unknown decision #{decision_id}")
      end

      def decision_id_for(decided_at, amends: false)
        "#{@manifest_id}@#{decided_at.iso8601}#{amends ? ':amended' : ''}"
      end

      # The version the unchanged page was individually approved under in the
      # old summary; its partition must keep that original interpretation.
      def retained_version_for(page_result)
        page_result.allowed_version_ids.first ||
          raise(ArgumentError,
                "page #{page_result.page_id} had no approved version to retain")
      end

      def check_page(page)
        table = page[:table]
        checks = table.columns.map do |column|
          check_column(table, column)
        end

        allowed =
          @candidate_version_ids.select do |version_id|
            version = @registry.find_version(version_id)
            next false unless version
            next false unless table.issue_date &&
                              version.effective_on?(table.issue_date)

            checks.all? do |check|
              check[:versions][version_id] == :approved
            end
          end

        PageResult.new(
          page_id: page[:page_id],
          table_id: table.table_id,
          issue_date: table.issue_date,
          allowed_version_ids: allowed,
          column_checks: checks,
          blocking_reason: allowed.empty? ? "no candidate fits this page" : nil
        )
      end

      def check_column(table, column)
        per_version =
          @candidate_version_ids.each_with_object({}) do |version_id, memo|
            version = @registry.find_version(version_id)
            memo[version_id] = column_verdict(version, table, column)
          end

        {
          header_coordinate: column.header_coordinate,
          raw_heading: column.raw_heading,
          display_heading: column.display_heading,
          approved_column: column.approved?,
          versions: per_version
        }
      end

      def column_verdict(version, table, column)
        if table.issue_date_missing?
          return :blocked_issue_date_missing
        end
        unless version && version.effective_on?(table.issue_date)
          return :blocked_not_effective
        end

        display = column.display_heading
        collision = table.collision_groups[display].size > 1
        if collision && !column.approved?
          return :blocked_heading_collision
        end
        unless version.interprets?(display)
          return :blocked_not_interpreted
        end

        :approved
      end

      def common_approved_versions(page_results)
        return [] if page_results.empty?

        page_results.map(&:allowed_version_ids).reduce(:&)
      end

      def build_decision(page_results, version_id, decided_at, amends_id)
        version = @registry.find_version(version_id)
        partitions =
          @pages.map do |page|
            build_partition(page, version)
          end

        decision =
          ManifestDecision.new(
            decision_id: decision_id_for(decided_at, amends: !amends_id.nil?),
            manifest_id: @manifest_id,
            decided_at: decided_at,
            page_results: page_results,
            partitions: partitions,
            selected_version_id: version_id,
            amends_decision_id: amends_id
          )
        @decisions << decision
        decision
      end

      def build_partition(page, version)
        table = page[:table]
        partition =
          AccountingPartition.new(
            partition_id: "#{@manifest_id}:#{page[:page_id]}",
            supplier_id: @supplier_id,
            manifest_id: @manifest_id,
            page_id: page[:page_id],
            version_id: version.version_id
          )

        table.each_cell do |cell|
          concept = version.concept_for(cell.display_heading)
          next unless concept

          partition.admit(
            supplier_id: table.supplier_id,
            table_id: table.table_id,
            cell_coordinate: cell.coordinate,
            header_coordinate: cell.column.header_coordinate,
            raw_heading: cell.raw_heading,
            display_heading: cell.display_heading,
            value: cell.value,
            concept: concept,
            issue_date: table.issue_date
          )
        end
        partition.seal(sealed_at: nil)
      end
    end
  end
end
