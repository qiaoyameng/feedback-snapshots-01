# frozen_string_literal: true

module SmarterCSV
  class Ledger
    # Append-only, versioned registry of precision grants.
    #
    # A grant says: "endpoint E may receive column C of contract K with at most
    # `scale` decimal places and at most `significant_digits` significant
    # digits, effective from batch `effective_batch` onwards."
    #
    # Grants are never mutated or deleted — a later, wider grant simply adds a
    # new entry with a later `effective_batch`. As a result:
    #  * the widened permission only changes what *actually applies* to batches
    #    at/after its effective point, and only for the listed column;
    #  * historical batches remain queryable under the scope that was in
    #    effect for them (`effective_grant(..., batch: old_seq)`).
    class PrecisionPolicy
      Grant = Struct.new(:endpoint, :contract, :column, :scale, :significant_digits, :effective_batch, keyword_init: true) do
        def to_h
          {
            'endpoint' => endpoint.to_s,
            'contract' => contract.to_s,
            'column' => column.to_s,
            'scale' => scale,
            'significant_digits' => significant_digits,
            'effective_batch' => effective_batch,
          }
        end
      end

      def initialize
        @grants = []
      end

      # Record a grant. `scale` and `significant_digits` are upper bounds;
      # nil means unbounded. `effective_batch` is the first batch sequence
      # number the grant applies to (default: from the beginning).
      def grant(endpoint:, contract:, column:, scale: nil, significant_digits: nil, effective_batch: 0)
        validate_bound!(:scale, scale)
        validate_bound!(:significant_digits, significant_digits)
        unless effective_batch.is_a?(Integer) && effective_batch >= 0
          raise ArgumentError, "effective_batch must be a non-negative Integer (got #{effective_batch.inspect})"
        end

        entry = Grant.new(
          endpoint: endpoint.to_sym,
          contract: contract.to_s,
          column: column.to_sym,
          scale: scale,
          significant_digits: significant_digits,
          effective_batch: effective_batch
        )
        @grants << entry
        entry
      end

      # The grant in effect for (endpoint, contract, column) at a given batch
      # sequence: the entry with the highest effective_batch not exceeding
      # `batch`. Later declarations win ties. Returns nil when nothing was
      # granted — nil means "not in scope for this endpoint".
      def effective_grant(endpoint:, contract:, column:, batch:)
        endpoint = endpoint.to_sym
        contract = contract.to_s
        column = column.to_sym
        best = nil
        best_key = nil
        @grants.each_with_index do |grant, index|
          next unless grant.endpoint == endpoint && grant.contract == contract && grant.column == column
          next if grant.effective_batch > batch

          key = [grant.effective_batch, index]
          if best_key.nil? || (key <=> best_key) > 0
            best = grant
            best_key = key
          end
        end
        best
      end

      # Snapshot of all grants in effect for an endpoint+contract at a batch:
      # { column_id => Grant }. Stored in archive manifests so historical
      # batches stay queryable under their original scope.
      def snapshot(endpoint:, contract:, batch:)
        endpoint = endpoint.to_sym
        contract = contract.to_s
        columns = @grants.select { |g| g.endpoint == endpoint && g.contract == contract }.map(&:column).uniq
        columns.each_with_object({}) do |column, acc|
          grant = effective_grant(endpoint: endpoint, contract: contract, column: column, batch: batch)
          acc[column] = grant if grant
        end
      end

      # All grants ever recorded (append-only history), oldest first.
      def history
        @grants.dup
      end

      private

      def validate_bound!(name, value)
        return if value.nil? || (value.is_a?(Integer) && value >= 0)

        raise ArgumentError, "#{name} must be nil or a non-negative Integer (got #{value.inspect})"
      end
    end
  end
end
