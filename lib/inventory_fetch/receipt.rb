# frozen_string_literal: true

require 'json'
require 'digest'
require 'httparty'

module InventoryFetch
  # An immutable record of one physical vendor request.
  #
  # It stores what the Ruby client actually put on the request line, not a
  # URL rebuilt afterwards. Coverage and item lookup always go through
  # +params+, which is parsed from that request line.
  Receipt = Struct.new(
    :key, :vendor, :condition_ids, :requirement_ids, :requirement_signatures, :batch,
    :query, :normalizer, :path, :response_code, :body_sha256,
    :payload, :served_groups, :started_at, :finished_at,
    :repair_for, :replay_of,
    keyword_init: true
  ) do
    def query_string
      path.to_s.split('?', 2)[1].to_s
    end

    def params
      @params ||= Wire.parse(query_string, style: csv? ? :csv : :repeat)
    end

    def csv?
      %w[json].include?(normalizer.to_s)
    end

    def records
      return [] if payload.nil?

      payload.is_a?(Array) ? payload : Array(payload['items'])
    end

    def item_ids
      records.map { |item| item.key?('sku') ? item['sku'].to_s : item['id'].to_s }
    end

    def declared_served_groups
      Array(served_groups).map(&:to_s)
    end

    def to_h
      {
        'key' => key,
        'vendor' => vendor,
        'condition_ids' => condition_ids,
        'requirement_ids' => requirement_ids,
        'requirement_signatures' => requirement_signatures,
        'batch' => batch,
        'query' => query,
        'normalizer' => normalizer,
        'path' => path,
        'response_code' => response_code,
        'body_sha256' => body_sha256,
        'payload' => payload,
        'served_groups' => served_groups,
        'started_at' => started_at,
        'finished_at' => finished_at,
        'repair_for' => repair_for,
        'replay_of' => replay_of
      }
    end

    def self.from_h(hash)
      new(**{
        key: hash['key'], vendor: hash['vendor'],
        condition_ids: hash['condition_ids'], requirement_ids: hash['requirement_ids'],
        requirement_signatures: hash['requirement_signatures'], batch: hash['batch'],
        query: hash['query'], normalizer: hash['normalizer'], path: hash['path'],
        response_code: hash['response_code'], body_sha256: hash['body_sha256'],
        payload: hash['payload'], served_groups: hash['served_groups'],
        started_at: hash['started_at'], finished_at: hash['finished_at'],
        repair_for: hash['repair_for'], replay_of: hash['replay_of']
      })
    end
  end

  # Executes HTTParty requests while capturing the exact request line.
  # The responder receives the raw Net::HTTP request and returns a response
  # object. Replay resolves from a source directory; live mode talks to the
  # vendor through Net::HTTP.
  class Transport
    attr_accessor :last_path
    attr_reader :responder

    def initialize(&responder)
      @responder = responder
    end

    def adapter
      transport = self
      lambda do |_uri, _options|
        connection = Object.new
        connection.define_singleton_method(:request) do |raw|
          transport.last_path = raw.path
          transport.responder.call(raw)
        end
        connection
      end
    end
  end
end
