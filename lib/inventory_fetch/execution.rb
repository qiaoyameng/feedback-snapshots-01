# frozen_string_literal: true

require 'json'
require 'digest'
require 'httparty'

module InventoryFetch
  # Runs one physical request through HTTParty for a unit of requirements and
  # records the exact request line HTTParty produced. Responses come from
  # +transport+ (a replay source directory or a live vendor connection).
  class Execution
    NORMALIZERS = {
      'rails' => nil,
      'nonrails' => HTTParty::Request::NON_RAILS_QUERY_STRING_NORMALIZER,
      'json' => HTTParty::Request::JSON_API_QUERY_STRING_NORMALIZER
    }.freeze

    def self.normalizer_for(name)
      return nil if name.nil? || name == 'rails'

      NORMALIZERS.fetch(name) { raise ArgumentError, "unknown normalizer #{name.inspect}" }
    end

    def self.default_normalizer_for(vendor)
      vendor.to_s == 'b' ? 'json' : 'rails'
    end

    def initialize(vendor:, base_uri:, path:, transport:, normalizer: nil)
      @vendor = vendor.to_s
      @base_uri = base_uri
      @path = path
      @transport = transport
      @normalizer = normalizer || self.class.default_normalizer_for(@vendor)
    end

    def call(requirements, batch: nil, repair_for: nil, replay_of: nil)
      request = VendorQuery.build(@vendor, requirements)
      started = monotonic_now

      response = HTTParty::Request.new(
        Net::HTTP::Get,
        @path,
        base_uri: @base_uri,
        query: request,
        query_string_normalizer: self.class.normalizer_for(@normalizer),
        connection_adapter: @transport.adapter,
        format: :json,
        follow_redirects: false
      ).perform

      path = @transport.last_path
      body = response.body.to_s
      digest = Digest::SHA256.hexdigest(body)
      payload = parse(body)
      key = Digest::SHA256.hexdigest("#{@vendor}\u0000#{path}\u0000#{digest}")

      Receipt.new(
        key: key,
        vendor: @vendor,
        condition_ids: requirements.map(&:condition_id).uniq,
        requirement_ids: requirements.map(&:id),
        requirement_signatures: requirements.map(&:signature),
        batch: batch,
        query: path.to_s.split('?', 2)[1].to_s,
        normalizer: @normalizer,
        path: path,
        response_code: response.code,
        body_sha256: digest,
        payload: payload,
        served_groups: served_groups(payload),
        started_at: started,
        finished_at: monotonic_now,
        repair_for: repair_for,
        replay_of: replay_of
      )
    end

    def build(requirements)
      VendorQuery.build(@vendor, requirements)
    end

    private

    def parse(body)
      return nil if body.strip.empty?

      JSON.parse(body)
    rescue JSON::ParserError
      nil
    end

    def served_groups(payload)
      return [] if payload.nil?

      declared = payload.is_a?(Hash) ? Array(payload['served_groups']) : []
      records = payload.is_a?(Array) ? payload : Array(payload['items'])
      (declared.map(&:to_s) + records.flat_map { |item| Array(item['groups']).map(&:to_s) }).uniq
    end

    def monotonic_now
      Process.clock_gettime(Process::CLOCK_MONOTONIC)
    end
  end
end
