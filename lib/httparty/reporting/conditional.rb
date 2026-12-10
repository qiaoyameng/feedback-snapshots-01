# frozen_string_literal: true

module HTTParty
  module Reporting
    # Builds the conditional headers sent to a catalogued address.
    #
    # A 304 only tells the caller that the representation matching those
    # headers is still current. The headers therefore always come from one
    # named piece of evidence, never from a status alone.
    class Conditional
      def self.request(evidence, exhausted: false)
        return {} if evidence.nil? || evidence.validator.empty? || exhausted

        headers = {}
        validator = evidence.validator
        headers['If-None-Match'] = validator['etag'] if validator['etag']
        headers['If-Modified-Since'] = validator['last-modified'] if validator['last-modified']
        headers
      end
    end
  end
end
