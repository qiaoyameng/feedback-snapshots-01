# frozen_string_literal: true

class CSV
  class Ledger
    class Error < StandardError
    end

    class MonthNotApproved < Error
    end

    class IncompleteImport < Error
    end

    class DuplicateEntry < Error
    end

    class DuplicateLedger < Error
    end

    class DuplicateSignedTotal < Error
    end

    class SignedTotalMismatch < Error
    end

    class TaxMismatch < Error
    end

    class OriginalAmountMismatch < Error
    end

    class DuplicateCorrection < Error
    end

    class InvalidCorrection < Error
    end

    class UnresolvedCorrection < Error
    end

    class InvalidAdjustment < Error
    end

    class AdjustmentNotReady < Error
    end

    class DuplicateAdjustment < Error
    end

    class UnknownStatement < Error
    end

    class AuditMismatch < Error
    end
  end
end
