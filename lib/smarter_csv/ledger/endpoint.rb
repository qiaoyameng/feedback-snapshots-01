# frozen_string_literal: true

module SmarterCSV
  class Ledger
    # A receiving/sending counterparty ("口"): its own approved precision
    # (via the PrecisionPolicy), its own input header vocabulary, and its own
    # usage scope — all keyed by stable column identity, never by bare header
    # name. Because settings are addressed by column id, one endpoint's
    # configuration can never change the meaning of another column in the
    # same table, even when two columns share a header name.
    class Endpoint
      attr_reader :name

      # headers: { [contract_id, column_id] => "header name" } — the header
      #          this endpoint expects in files emitted for it. Columns without
      #          an entry keep the contract's own header name.
      # scope:   :all, or { contract_id => [column_id, ...] } — the contracts
      #          and columns this endpoint is approved to receive.
      def initialize(name, headers: {}, scope: :all)
        @name = name.to_sym
        @headers = headers.each_with_object({}) { |(key, value), acc| acc[[key[0].to_s, key[1].to_sym]] = value.to_s }
        @scope =
          case scope
          when :all then :all
          when Hash then scope.each_with_object({}) { |(contract_id, columns), acc| acc[contract_id.to_s] = columns.map(&:to_sym) }
          else raise ArgumentError, "scope must be :all or a Hash of contract_id => [column_id, ...]"
          end
      end

      # The header name to write for a column when emitting to this endpoint.
      def header_for(contract, column)
        @headers.fetch([contract.id, column.id], column.name)
      end

      # :all, an Array of column ids, or nil when the endpoint has no approved
      # scope for the contract at all.
      def scope_for(contract_id)
        case @scope
        when :all then :all
        else @scope[contract_id.to_s]
        end
      end

      # Columns of the contract this endpoint may receive. Raises ScopeError
      # when the contract is outside the endpoint's approved scope.
      def scoped_columns(contract)
        scope = scope_for(contract.id)
        raise ScopeError.new(
          "endpoint #{@name.inspect} has no approved scope for contract #{contract.id}",
          contract_id: contract.id, endpoint: @name
        ) if scope.nil?

        return contract.columns if scope == :all

        unknown = scope - contract.columns.map(&:id)
        unless unknown.empty?
          raise ScopeError.new(
            "endpoint #{@name.inspect} scope lists unknown columns #{unknown.inspect} for contract #{contract.id}",
            contract_id: contract.id, endpoint: @name
          )
        end
        contract.columns.select { |col| scope.include?(col.id) }
      end
    end
  end
end
