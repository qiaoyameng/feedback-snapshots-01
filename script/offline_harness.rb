# frozen_string_literal: true

require 'httparty'

module HTTParty
  # A tiny loopback-free harness for exercising HTTParty against canned
  # responses. Used by the daily report acceptance script, which has to run
  # offline (this environment has no RSpec or network access).
  module OfflineHarness
    # One canned HTTP response.
    class Response
      attr_accessor :uri, :body, :code, :content_type, :location

      def initialize(code:, body: '', content_type: nil, location: nil, uri: nil)
        @code = code
        @body = body
        @content_type = content_type
        @location = location
        @uri = uri
      end

      def response_class
        Net::HTTPResponse::CODE_TO_OBJ.fetch(code.to_s) do
          Net::HTTPResponse::CODE_CLASS_TO_OBJ.fetch("#{code.to_s[0]}xx")
        end
      end

      def build
        net = response_class.new('1.1', code.to_s, '')
        net.initialize_http_header('content-type' => content_type) if content_type
        net.initialize_http_header('location' => location) if location
        net.instance_variable_set(:@uri, uri)

        canned = self
        net.define_singleton_method(:body) { canned.body }
        net.define_singleton_method(:read_body) { |&block| block.call(canned.body) unless canned.body.nil? }
        net
      end
    end

    # Stands in for Net::HTTP and serves the given responses in order.
    class Connection
      def initialize(responses)
        @responses = responses
      end

      def request(_request)
        response = @responses.shift || raise('no canned response left')
        built = response.build
        built.uri = response.uri if response.uri
        yield built if block_given?
        built
      end
    end
  end
end
