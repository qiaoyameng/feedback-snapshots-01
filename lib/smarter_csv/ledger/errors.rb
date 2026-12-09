# frozen_string_literal: true

module SmarterCSV
  class Ledger
    # Base class for all ledger errors. Rescue this to catch any
    # receive/emit/publish failure raised by the ledger layer.
    class Error < SmarterCSV::Error; end

    # Raised when the physical headers of a received file cannot be reconciled
    # with the contract version it claims to follow — e.g. two columns share a
    # header name and the physical order does not match the contract ("same-name
    # column mixup"). Carries enough context to tell exactly which header
    # occurrence could not be resolved to a column identity.
    class ColumnIdentityConflict < Error
      attr_reader :contract_id, :version, :header, :position, :expected

      def initialize(message, contract_id: nil, version: nil, header: nil, position: nil, expected: nil)
        super(message)
        @contract_id = contract_id
        @version = version
        @header = header
        @position = position
        @expected = expected
      end
    end

    # Raised when a value cannot be emitted to an endpoint without changing it,
    # because the endpoint's granted precision (scale and/or significant digits)
    # cannot represent the value exactly — e.g. 0.005 at a 2-decimal interface
    # that forbids changing values. This is a *genuine* cannot-emit condition,
    # distinct from a column mixup or a mis-typed identifier. The column
    # identity is always part of the error.
    class UnemittableValueError < Error
      attr_reader :contract_id, :column_id, :column_name, :endpoint, :value, :reason, :grant

      def initialize(message, contract_id:, column_id:, column_name:, endpoint:, value:, reason:, grant: nil)
        super(message)
        @contract_id = contract_id
        @column_id = column_id
        @column_name = column_name
        @endpoint = endpoint
        @value = value
        @reason = reason # :scale or :significant_digits
        @grant = grant
      end
    end

    # Raised when an identifier was loaded under the wrong type ("mis-loaded
    # identifier type"): a numeric value shows up where a literal identifier is
    # declared (leading zeros already lost upstream, e.g. 123 instead of
    # "00123"), or an identifier-shaped token (e.g. "01E3") shows up in a
    # numeric column that did not explicitly opt into scientific notation.
    class IdentifierTypeError < Error
      attr_reader :column_id, :column_name, :value

      def initialize(message, column_id: nil, column_name: nil, value: nil)
        super(message)
        @column_id = column_id
        @column_name = column_name
        @value = value
      end
    end

    # Raised when a value cannot be parsed as its column's declared type
    # (e.g. non-numeric text in an :amount column). Distinct from
    # IdentifierTypeError: the value is not identifier-shaped, it is simply
    # not a valid member of the declared type.
    class ValueTypeError < Error
      attr_reader :column_id, :column_name, :value

      def initialize(message, column_id: nil, column_name: nil, value: nil)
        super(message)
        @column_id = column_id
        @column_name = column_name
        @value = value
      end
    end

    # Raised when an endpoint has no grant covering the requested contract or
    # column — the request is outside the endpoint's approved scope.
    class ScopeError < Error
      attr_reader :contract_id, :column_id, :endpoint

      def initialize(message, contract_id: nil, column_id: nil, endpoint: nil)
        super(message)
        @contract_id = contract_id
        @column_id = column_id
        @endpoint = endpoint
      end
    end

    # Raised when a contract (id / version) is not registered with the ledger.
    class UnknownContract < Error; end
  end
end
