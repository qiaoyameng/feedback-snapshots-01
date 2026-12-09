# frozen_string_literal: true

module SmarterCSV
  module BoxReconciliation
    # The result of reconciliation. +allocation+ is non-nil only for a unique
    # allocation; +witnesses+ carries every exposed balanced allocation.
    class Outcome
      attr_reader :witnesses

      def initialize(problem:, witnesses:)
        @problem = problem
        @witnesses = witnesses
        freeze
      end

      def unique?
        @witnesses.length == 1
      end

      def ambiguous?
        !unique?
      end

      def allocation
        unique? ? @witnesses.first : nil
      end

      def diagnosis
        nil
      end

      def deliverable?
        true
      end

      def status
        unique? ? :unique : :ambiguous
      end

      def to_h
        {
          status: status,
          delivery: allocation&.to_h,
          witnesses: @witnesses.map(&:to_h)
        }
      end
    end

    # A structured account of why no joint allocation exists.
    class Diagnosis
      attr_reader :diagnosis

      def initialize(problem:, diagnosis:)
        @problem = problem
        @diagnosis = diagnosis
        freeze
      end

      def allocation
        nil
      end

      def witnesses
        []
      end

      def unique?
        false
      end

      def ambiguous?
        false
      end

      def deliverable?
        false
      end

      def status
        :unreconcilable
      end

      def boxes
        @diagnosis[:boxes]
      end

      def batches
        @diagnosis[:batches]
      end

      def unserviceable_boxes
        @diagnosis[:unserviceable_boxes]
      end

      def unplaceable_batches
        @diagnosis[:unplaceable_batches]
      end

      def quantity_mismatch
        @diagnosis[:quantity_mismatch]
      end

      def message
        @diagnosis[:message]
      end

      def to_h
        @diagnosis
      end
    end
  end
end
