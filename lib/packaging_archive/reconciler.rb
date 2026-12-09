# frozen_string_literal: true

require_relative 'catalog'
require_relative 'reception'
require_relative 'errors'

module PackagingArchive
  # Exact whole-case equivalence. Returns the case count only when the pieces
  # divide the case size with no remainder; 25 pieces against a 24/case pack
  # therefore can never be misreported as 2 cases.
  def self.whole_case_equivalent(pieces, packaging)
    return nil unless packaging.case?

    pieces = Integer(pieces)
    return nil unless (pieces % packaging.size).zero?

    pieces / packaging.size
  end

  # One reconciled reception line with every representation it can legally take.
  class ReconciledLine
    attr_reader :record, :source, :edition_id, :packaging, :resolution, :reason

    def initialize(record:, source:, edition_id: nil, packaging: nil, resolution:, reason: nil)
      @record = record
      @source = source
      @edition_id = edition_id
      @packaging = packaging
      @resolution = resolution
      @reason = reason
      freeze
    end

    def dual?
      @resolution == :dual
    end

    def loose?
      @resolution == :loose
    end

    def conflict?
      @resolution == :conflict
    end

    def pieces
      return nil if conflict?
      return @record.quantity if @record.unit == :piece

      @packaging.pieces_for(@record.quantity)
    end

    # Every legal packaging format for this line, each traceable to the same
    # raw reception. A case format appears only when the equivalence is exact.
    def representations
      return [] if conflict?

      total_pieces = pieces
      formats = [{ unit: :piece, quantity: total_pieces, exact: true }]
      cases = PackagingArchive.whole_case_equivalent(total_pieces, @packaging)
      formats << { unit: :case, quantity: cases, exact: true, size: @packaging.size } unless cases.nil?
      formats
    end

    def to_h
      hash = {
        record_id: @record.record_id,
        site: @record.site,
        spec: @record.spec,
        resolution: @resolution,
        source: @source.to_h,
      }
      hash[:edition] = @edition_id unless @edition_id.nil?
      hash[:packaging] = @packaging.to_h unless @packaging.nil?
      hash[:pieces] = pieces unless pieces.nil?
      hash[:representations] = representations unless conflict?
      hash[:reason] = @reason unless @reason.nil?
      hash
    end
  end

  # Result of reconciling one raw reception against the catalog.
  class Reconciliation
    attr_reader :lines

    def initialize(lines)
      @lines = lines.freeze
    end

    def dual
      @lines.select(&:dual?)
    end

    def loose
      @lines.select(&:loose?)
    end

    def conflicts
      @lines.select(&:conflict?)
    end

    def find(record_id)
      @lines.find { |line| line.record.record_id == record_id }
    end

    # Round-trip guard: every dual line must satisfy cases * size == pieces
    # in both directions.
    def verified?
      dual.all? do |line|
        case_format = line.representations.find { |format| format[:unit] == :case }
        case_format[:quantity] * case_format[:size] == line.pieces &&
          line.pieces / case_format[:size] == case_format[:quantity]
      end
    end
  end

  class Reconciler
    def initialize(catalog)
      @catalog = catalog
    end

    def reconcile(reception)
      lines = reception.records.map { |record| reconcile_record(record) }
      Reconciliation.new(lines)
    end

    private

    def reconcile_record(record)
      edition, packaging, resolution = @catalog.resolve(
        site: record.site,
        spec: record.spec,
        on: record.business_date,
        edition_id: record.signed_edition
      )

      if resolution == :pending_review
        return conflict_line(record, :ambiguous_attribution, edition)
      end

      classify(record, edition, packaging)
    rescue UnknownVersionError => e
      conflict_line(record, e.message, nil)
    end

    def classify(record, edition, packaging)
      if record.unit == :piece
        cases = PackagingArchive.whole_case_equivalent(record.quantity, packaging)
        resolution = cases.nil? ? :loose : :dual
      else
        resolution = :dual
      end

      ReconciledLine.new(
        record: record,
        source: record.source,
        edition_id: edition.edition,
        packaging: packaging,
        resolution: resolution
      )
    end

    def conflict_line(record, reason, edition)
      ReconciledLine.new(
        record: record,
        source: record.source,
        edition_id: edition&.edition,
        packaging: nil,
        resolution: :conflict,
        reason: reason
      )
    end
  end
end
