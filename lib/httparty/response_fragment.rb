# frozen_string_literal: true

require 'delegate'

module HTTParty
  # Allow access to http_response and code by delegation on fragment
  class ResponseFragment < SimpleDelegator
    attr_reader :http_response, :connection

    def code
      @http_response.code.to_i
    end

    # Address that produced the fragment, after any redirects.
    def uri
      @http_response.respond_to?(:uri) ? @http_response.uri : nil
    end
    alias_method :url, :uri

    # Media type actually in effect for the fragment's body.
    def media_type
      Mimetype.extract(@http_response['content-type'])
    end

    def initialize(fragment, http_response, connection)
      @fragment = fragment
      @http_response = http_response
      @connection = connection
      super fragment
    end
  end
end
