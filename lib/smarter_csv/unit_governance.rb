# frozen_string_literal: true

require 'date'
require 'bigdecimal'
require 'set'

module SmarterCSV
  # UnitGovernance keeps measurement values honest across unit-rule changes.
  #
  # A column label (e.g. "WT") can mean different units under different rule
  # versions: an older registration may define it as tonnes while a newer header
  # version uses the same label for kilograms. Every published value therefore
  # has to carry the evidence it was derived from (source column, unit and the
  # exact conversion version), so that:
  #
  #   * historical results can be reopened against the evidence valid at the
  #     time of the trade, instead of being silently re-interpreted;
  #   * recalculation only happens inside batches explicitly approved by a
  #     supervisor and only under an authorized rule version;
  #   * values with a unique official rule become official findings, values
  #     without a rule or with conflicting rules stay pending review, and
  #     values whose raw format is invalid are rejected outright.
  module UnitGovernance
    CANONICAL_UNIT = 'kg'
    NUMERIC_VALUE_REGEX = /\A[+-]?\d+(?:\.\d+)?\z/.freeze

    STATUSES = [:official, :pending, :rejected].freeze

    class RuleError < SmarterCSV::Error; end

    # Raised when no registered rule version covers a column at a given time.
    class MissingRuleError < RuleError; end

    # Raised when several same-priority rule versions resolve the same column
    # at the same time (for example an old tonne rule and a new kilogram rule
    # left overlapping). The matching candidates are attached for review.
    class AmbiguousRuleError < RuleError
      attr_reader :column, :candidates

      def initialize(message, column:, candidates:)
        super(message)
        @column = column
        @candidates = candidates
      end
    end

    # Raised when an observation cannot be interpreted as a numeric value at all.
    class InvalidFormatError < RuleError
      attr_reader :source_id

      def initialize(message, source_id: nil)
        super(message)
        @source_id = source_id
      end
    end

    # Raised when a lifecycle transition is not permitted (e.g. issuing a
    # pending finding, reopening a report that was never signed).
    class AuthorizationError < RuleError; end

    module Util
      module_function

      def to_date(value)
        return value if value.is_a?(Date)
        Date.parse(value.to_s)
      end
    end

    # One immutable version of a unit conversion rule.
    #
    # factor converts a raw value into the canonical unit (kilograms):
    # canonical_value = raw_value * factor. A tonne rule therefore carries
    # factor 1000 while a kilogram rule carries factor 1.
    class RuleVersion
      attr_reader :rule_id, :version, :column, :unit, :factor,
                  :effective_from, :effective_to, :priority, :column_versions

      def initialize(rule_id:, column:, unit:, factor:, effective_from:,
                     version: 1, effective_to: nil, priority: 0, column_versions: nil)
        @rule_id = rule_id.to_s
        @version = Integer(version)
        @column = column.to_s
        @unit = unit.to_s
        @factor = BigDecimal(factor.to_s)
        @effective_from = Util.to_date(effective_from)
        @effective_to = effective_to.nil? ? nil : Util.to_date(effective_to)
        @priority = Integer(priority)
        @column_versions = column_versions.nil? ? nil : Array(column_versions).map(&:to_s)
        freeze
      end

      def identity
        "#{rule_id}@v#{version}"
      end

      def active_on?(date)
        date = Util.to_date(date)
        effective_from <= date && (effective_to.nil? || date < effective_to)
      end

      def applies_to?(column_version)
        return true if column_versions.nil?
        return false if column_version.nil?

        column_versions.include?(column_version.to_s)
      end
    end

    # Holds every registered rule version and resolves the unique official rule
    # for a column at a point in time (and optionally for a specific header
    # version). Missing rules and same-priority conflicts are surfaced as
    # explicit errors instead of guesses.
    class RuleBook
      def initialize(rules = [])
        @rules = []
        @identities = Set.new
        rules.each { |rule| add_rule(rule) }
      end

      def add_rule(rule)
        unless rule.is_a?(RuleVersion)
          raise RuleError, 'can only register RuleVersion instances'
        end
        if @identities.include?(rule.identity)
          raise RuleError, "rule version #{rule.identity} is already registered"
        end

        @identities << rule.identity
        @rules << rule
        rule
      end

      def register(rule_id:, column:, unit:, factor:, effective_from:,
                   version: 1, effective_to: nil, priority: 0, column_versions: nil)
        add_rule(
          RuleVersion.new(
            rule_id: rule_id, column: column, unit: unit, factor: factor,
            effective_from: effective_from, version: version,
            effective_to: effective_to, priority: priority,
            column_versions: column_versions
          )
        )
      end

      def rules
        @rules.dup
      end

      def active_rules(column, date, column_version = nil)
        date = Util.to_date(date)
        @rules.select do |rule|
          rule.column == column.to_s &&
            rule.active_on?(date) &&
            rule.applies_to?(column_version)
        end
      end

      # Returns the unique highest-priority rule, or raises MissingRuleError /
      # AmbiguousRuleError. Same-priority rules with different units (or
      # different versions) cannot be resolved without human review.
      def official_rule(column, date, column_version = nil)
        active = active_rules(column, date, column_version)
        raise MissingRuleError, "no unit rule registered for column #{column}" if active.empty?

        top_priority = active.map(&:priority).max
        candidates = active.select { |rule| rule.priority == top_priority }
        distinct_versions = candidates.map(&:identity).uniq
        distinct_units = candidates.map(&:unit).uniq

        if distinct_versions.size > 1 || distinct_units.size > 1
          raise AmbiguousRuleError.new(
            "conflicting unit rules for column #{column} on #{Util.to_date(date)}",
            column: column.to_s,
            candidates: candidates
          )
        end

        candidates.first
      end
    end

    # A raw value observed on an incoming document. observed_at is the business
    # event time (e.g. the trade date); filed_at is when the document reached
    # the archive. Rule resolution always uses observed_at, never filed_at.
    class Observation
      attr_reader :source_id, :batch_id, :column, :column_version,
                  :raw_value, :observed_at, :filed_at

      def initialize(source_id:, column:, raw_value:, observed_at:,
                     column_version: nil, batch_id: nil, filed_at: nil)
        @source_id = source_id.to_s
        @batch_id = batch_id.nil? ? nil : batch_id.to_s
        @column = column.to_s
        @column_version = column_version.nil? ? nil : column_version.to_s
        @raw_value = raw_value
        @observed_at = Util.to_date(observed_at)
        @filed_at = filed_at.nil? ? nil : Util.to_date(filed_at)
        freeze
      end

      def fingerprint
        [source_id, batch_id, column, column_version, raw_value.to_s, observed_at.iso8601]
      end

      def valid_format?
        return true if raw_value.is_a?(Numeric) && !raw_value.is_a?(Complex)

        raw_value.is_a?(String) && NUMERIC_VALUE_REGEX.match?(raw_value)
      end
    end

    # The classified result for one observation. Findings are immutable;
    # lifecycle changes (reopen, recalculation) append a new finding version to
    # the source's history instead of mutating an existing record.
    class Finding
      attr_reader :source_id, :batch_id, :column, :column_version, :raw_value, :observed_at,
                  :status, :reason, :canonical_value, :canonical_unit, :unit, :factor,
                  :rule_id, :rule_version, :sequence, :reopened_from, :recalculated, :issued

      def initialize(source_id:, batch_id:, column:, column_version:, raw_value:, observed_at:,
                     status:, sequence:, reason: nil, canonical_value: nil, unit: nil,
                     factor: nil, rule_id: nil, rule_version: nil,
                     reopened_from: nil, recalculated: false, issued: false)
        @source_id = source_id
        @batch_id = batch_id
        @column = column
        @column_version = column_version
        @raw_value = raw_value
        @observed_at = observed_at
        @status = status
        @reason = reason
        @canonical_value = canonical_value
        @canonical_unit = canonical_value.nil? ? nil : CANONICAL_UNIT
        @unit = unit
        @factor = factor
        @rule_id = rule_id
        @rule_version = rule_version
        @sequence = sequence
        @reopened_from = reopened_from
        @recalculated = recalculated
        @issued = issued
        freeze
      end

      def official?
        status == :official
      end

      def pending?
        status == :pending
      end

      def rejected?
        status == :rejected
      end

      def issued?
        issued == true
      end

      def recalculated?
        recalculated == true
      end

      # Audit trail for an official value: the original column, the unit it was
      # measured in and the exact conversion version that produced it.
      def provenance
        return nil unless official?

        {
          source_column: column,
          column_version: column_version,
          unit: unit,
          factor: factor,
          canonical_unit: canonical_unit,
          rule_id: rule_id,
          rule_version: rule_version
        }
      end
    end

    # A supervisor approval to recalculate one or more batches. Scoping to
    # columns is supported; anything outside the approved batches or columns is
    # guaranteed to stay untouched.
    class Authorization
      attr_reader :id, :batch_ids, :columns, :approver, :authorized_at

      def initialize(batch_ids:, approver:, authorized_at:, columns: nil, id: nil)
        @id = id || "auth-#{object_id}"
        @batch_ids = Array(batch_ids).map(&:to_s)
        @columns = columns.nil? ? nil : Array(columns).map(&:to_s)
        @approver = approver.to_s
        @authorized_at = Util.to_date(authorized_at)
        freeze
      end

      def covers_batch?(batch_id)
        @batch_ids.include?(batch_id.to_s)
      end

      def covers_column?(column)
        @columns.nil? || @columns.include?(column.to_s)
      end
    end

    # Main entry point. Owns the rule book, the current finding per source, the
    # full version history and the set of batches actually recalculated.
    class Engine
      attr_reader :rule_book, :authorizations, :recalculated_batches

      def initialize(rule_book = RuleBook.new)
        @rule_book = rule_book
        @current = {}
        @history = Hash.new { |hash, key| hash[key] = [] }
        @fingerprints = {}
        @authorizations = []
        @recalculated_batches = Set.new
      end

      # Classifies an observation. Re-submitting the exact same source document
      # is idempotent and returns the existing finding; a source id reused with
      # different evidence is rejected so signed evidence can never be silently
      # overwritten.
      def ingest(observation)
        observation = coerce_observation(observation)

        existing = @current[observation.source_id]
        if existing
          if @fingerprints[observation.source_id] == observation.fingerprint
            return existing
          end

          raise RuleError, "conflicting evidence re-submitted for source #{observation.source_id}"
        end

        finding = classify(observation)
        @fingerprints[observation.source_id] = observation.fingerprint
        store(finding)
        finding
      end

      def ingest_many(observations)
        observations.map { |observation| ingest(observation) }
      end

      # Signs an official finding as a published report.
      def issue(source_id)
        finding = find!(source_id)
        unless finding.official?
          raise AuthorizationError, "only official findings can be issued (source #{source_id})"
        end

        replace(finding, issued: true)
      end

      # Reopens an already issued finding against the evidence that was valid at
      # the time of the event. The value and provenance are preserved exactly;
      # a new history version is appended and the report returns to unsigned.
      def reopen(source_id)
        finding = find!(source_id)
        unless finding.issued?
          raise AuthorizationError, "only issued findings can be reopened (source #{source_id})"
        end

        copy(finding, reopened_from: finding.sequence, issued: false)
      end

      # Records a supervisor approval and immediately applies it. Only issued,
      # official findings inside the approved batches (and columns, when scoped)
      # are eligible, and only when a newer unique official rule exists.
      def authorize_recalculation(batch_ids:, approver:, authorized_at:, columns: nil, id: nil)
        authorization = Authorization.new(
          batch_ids: batch_ids,
          approver: approver,
          authorized_at: authorized_at,
          columns: columns,
          id: id
        )
        @authorizations << authorization
        apply_authorization(authorization)
      end

      def finding(source_id)
        @current[source_id.to_s]
      end

      def find!(source_id)
        finding(source_id) or raise RuleError, "no finding for source #{source_id}"
      end

      def history(source_id)
        @history[source_id.to_s].dup
      end

      def findings
        @current.values.dup
      end

      def official_findings
        findings.select(&:official?)
      end

      def pending_findings
        findings.select(&:pending?)
      end

      def rejected_findings
        findings.select(&:rejected?)
      end

      private

      def coerce_observation(observation)
        observation.is_a?(Observation) ? observation : Observation.new(**observation)
      end

      def classify(observation)
        unless observation.valid_format?
          return build_finding(observation, status: :rejected, reason: :invalid_format)
        end

        rule =
          begin
            @rule_book.official_rule(
              observation.column, observation.observed_at, observation.column_version
            )
          rescue MissingRuleError
            return build_finding(observation, status: :pending, reason: :missing_rule)
          rescue AmbiguousRuleError
            return build_finding(observation, status: :pending, reason: :ambiguous_rule)
          end

        build_finding(
          observation,
          status: :official,
          rule: rule,
          canonical_value: BigDecimal(observation.raw_value.to_s) * rule.factor
        )
      end

      def apply_authorization(authorization)
        recalculated_sources = []

        findings.each do |finding|
          next unless finding.issued? && finding.official?
          next unless authorization.covers_batch?(finding.batch_id)
          next unless authorization.covers_column?(finding.column)

          rule =
            begin
              @rule_book.official_rule(
                finding.column, authorization.authorized_at, finding.column_version
              )
            rescue MissingRuleError, AmbiguousRuleError
              next
            end

          next if rule.rule_id == finding.rule_id && rule.version == finding.rule_version

          copy(
            finding,
            rule: rule,
            canonical_value: BigDecimal(finding.raw_value.to_s) * rule.factor,
            recalculated: true,
            issued: true
          )
          recalculated_sources << finding.source_id
          @recalculated_batches << finding.batch_id
        end

        {
          authorization: authorization,
          recalculated_sources: recalculated_sources,
          recalculated_batch_ids: @recalculated_batches.to_a
        }
      end

      def build_finding(observation, status:, reason: nil, rule: nil, canonical_value: nil,
                        recalculated: false, issued: false, reopened_from: nil)
        Finding.new(
          source_id: observation.source_id,
          batch_id: observation.batch_id,
          column: observation.column,
          column_version: observation.column_version,
          raw_value: observation.raw_value,
          observed_at: observation.observed_at,
          status: status,
          reason: reason,
          canonical_value: canonical_value,
          unit: rule&.unit,
          factor: rule&.factor,
          rule_id: rule&.rule_id,
          rule_version: rule&.version,
          sequence: next_sequence(observation.source_id),
          reopened_from: reopened_from,
          recalculated: recalculated,
          issued: issued
        )
      end

      def copy(finding, rule: nil, canonical_value: nil, recalculated: finding.recalculated,
               issued: finding.issued, reopened_from: finding.reopened_from)
        new_finding = Finding.new(
          source_id: finding.source_id,
          batch_id: finding.batch_id,
          column: finding.column,
          column_version: finding.column_version,
          raw_value: finding.raw_value,
          observed_at: finding.observed_at,
          status: finding.status,
          reason: finding.reason,
          canonical_value: canonical_value.nil? ? finding.canonical_value : canonical_value,
          unit: rule.nil? ? finding.unit : rule.unit,
          factor: rule.nil? ? finding.factor : rule.factor,
          rule_id: rule.nil? ? finding.rule_id : rule.rule_id,
          rule_version: rule.nil? ? finding.rule_version : rule.version,
          sequence: next_sequence(finding.source_id),
          reopened_from: reopened_from,
          recalculated: recalculated,
          issued: issued
        )
        store(new_finding)
        new_finding
      end

      def replace(finding, **changes)
        new_finding = Finding.new(
          source_id: finding.source_id,
          batch_id: finding.batch_id,
          column: finding.column,
          column_version: finding.column_version,
          raw_value: finding.raw_value,
          observed_at: finding.observed_at,
          status: finding.status,
          reason: finding.reason,
          canonical_value: finding.canonical_value,
          unit: finding.unit,
          factor: finding.factor,
          rule_id: finding.rule_id,
          rule_version: finding.rule_version,
          sequence: next_sequence(finding.source_id),
          reopened_from: finding.reopened_from,
          recalculated: finding.recalculated,
          **changes
        )
        store(new_finding)
        new_finding
      end

      def store(finding)
        @history[finding.source_id] << finding
        @current[finding.source_id] = finding
      end

      def next_sequence(source_id)
        @history[source_id].size + 1
      end
    end
  end
end
