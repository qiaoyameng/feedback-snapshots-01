# frozen_string_literal: true

module HTTParty
  module Reporting
    # Adapter for a real HTTP client. Tests inject a callable instead, but the
    # production path is a thin wrapper around HTTParty's own request API.
    class HttpFetcher
      def initialize(client = HTTParty, allow_redirects: true)
        @client = client
        @allow_redirects = allow_redirects
      end

      def call(url, headers = {}, _regions = [])
        response = @client.get(
          url,
          headers: headers,
          no_follow: !@allow_redirects
        )
        FetchResponse.new(
          status: response.code,
          body: response.body,
          headers: response.headers,
          url: response.request && response.request.path
        )
      end
    end
  end
end
