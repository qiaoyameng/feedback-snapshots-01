# frozen_string_literal: true

require_relative 'source'

module PackagingArchive
  # One raw reception line, kept exactly as received. Nothing here is rewritten
  # by a catalog change; reconciled views are derived on demand and carry a
  # reference back to this record.
  class ReceptionRecord
    attr_reader :record_id, :site, :spec, :quantity, :unit, :business_date,
                :signed_edition, :source

    def initialize(record_id:, site:, spec:, quantity:, unit:, business_date:,
                   signed_edition: nil, source: nil)
      @record_id = record_id
      @site = site
      @spec = spec
      @quantity = Integer(quantity)
      @unit = unit.to_sym
      raise InvalidRecordError, "unknown unit #{@unit.inspect}" unless %i[case piece].include?(@unit)

      @business_date = business_date
      @signed_edition = signed_edition
      @source = source
      freeze
    end

    # Total material expressed in pieces, given the packaging the line was
    # written against. Case lines need the catalog to be translated.
    def pieces(packaging = nil)
      return @quantity if @unit == :piece
      raise InvalidRecordError, "case line #{@record_id} needs packaging to count pieces" if packaging.nil?

      packaging.pieces_for(@quantity)
    end
  end

  class Reception
    attr_reader :origin, :records

    def initialize(origin)
      @origin = origin
      @records = []
    end

    def add(record)
      @records << record
      self
    end

    def by_id
      @records.to_h { |record| [record.record_id, record] }
    end
  end
end
