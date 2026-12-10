# frozen_string_literal: true

class CSV
  module Archive
    # A continuation page for a record that was received only partially.
    #
    # +data+ is the raw page body. +offset+ is the byte position in the
    # original scroll where +data+ starts. +prefix+ is an optional copy of the
    # bytes that the page expects to find at +offset+; it is used to reject a
    # page that only looks similar. +receipt+ is the receipt of the previously
    # confirmed record (record A).
    class Page
      attr_reader :data
      attr_reader :offset
      attr_reader :prefix
      attr_reader :receipt

      def initialize(data, offset: nil, prefix: nil, receipt: nil)
        data = data.to_s
        @data = data.dup.force_encoding(Encoding::BINARY)
        @encoding = data.encoding
        @offset = offset
        @prefix = prefix&.to_s
        @receipt = receipt&.to_s
      end

      alias_method :position, :offset
      alias_method :boundary, :offset
      alias_method :body, :data
      alias_method :bytes, :data

      # The encoding of the original page text.
      def encoding
        @encoding
      end
    end
  end
end
