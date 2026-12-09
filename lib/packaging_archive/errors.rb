# frozen_string_literal: true

module PackagingArchive
  class Error < StandardError; end

  class DuplicatePackagingError < Error; end

  class UnknownVersionError < Error; end

  class InvalidRecordError < Error; end

  class NoFeasiblePackagingError < Error; end
end
