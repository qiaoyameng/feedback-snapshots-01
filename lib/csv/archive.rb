# frozen_string_literal: true

require_relative "archive/errors"
require_relative "archive/page"
require_relative "archive/checkpoint"
require_relative "archive/field"
require_relative "archive/record"
require_relative "archive/reconciliation"
require_relative "archive/scanner"
require_relative "archive/record_parser"
require_relative "archive/reader"
require_relative "archive/emitter"

class CSV
  # \CSV::Archive is an opt-in layer for device archive scrolls.
  #
  # It keeps the plain CSV behavior untouched. It adds:
  # - typed fields that preserve leading zeros in identifiers;
  # - actual quoting per field;
  # - per-record source lines and raw byte ranges;
  # - continuation pages that can complete a record opened in a previous
  #   scroll page;
  # - an incremental emitter that never sends an already confirmed record
  #   twice.
  module Archive
    module_function

    # Reads a scroll and returns its confirmed records.
    def read(data, **options)
      reader = Reader.new(**options)
      reader.feed(data)
      reader.records
    end

    def reader(**options)
      Reader.new(**options)
    end

    def writer(output = nil, **options)
      Writer.new(output, **options)
    end

    def emitter(**options)
      Emitter.new(**options)
    end

    def page(data, **options)
      Page.new(data, **options)
    end
  end
end
