# frozen_string_literal: true

require 'csv'
require 'digest'
require 'json'
require 'time'

module HTTParty
  # Evidence-based delivery for catalogued monthly reports.
  #
  # A catalog points at the CSV address for the current release. A conditional
  # request can confirm that a representation is unchanged, but a 304 carries
  # no rows. Reporting therefore keeps a body and its validator separately,
  # records which cached body a 304 actually revalidated, and only treats a
  # region as delivered when a body belonging to the catalogued release is
  # available.
  module Reporting
    VERSION = '1.0.0'

    VALIDATOR_NAMES = %w[etag last-modified].freeze

    module_function

    # Region names are compared without surrounding whitespace or case.
    def region_key(region)
      region.to_s.strip.downcase
    end

    # Normalizes ETag/Last-Modified pairs from an evidence, a response, or a
    # caller-supplied hash. Unknown X-* headers are retained so a server-defined
    # validator can be echoed too.
    def normalize_validator(value)
      return {} if value.nil?

      pairs =
        if value.respond_to?(:validators) && value.respond_to?(:headers)
          value.validators.each_pair.to_a
        elsif value.respond_to?(:each_pair)
          value.each_pair.to_a
        elsif value.respond_to?(:to_h)
          value.to_h.to_a
        else
          []
        end

      pairs.each_with_object({}) do |(name, raw), result|
        key = name.to_s.downcase.tr('_', '-').strip
        key = 'etag' if key == 'if-none-match'
        key = 'last-modified' if key == 'if-modified-since'
        next unless VALIDATOR_NAMES.include?(key) || key.start_with?('x-')

        text = raw.nil? ? nil : raw.to_s.strip
        next if text.nil? || text.empty?

        result[key] = text
      end
    end

    # Pulls validators out of a response header object. Accepts Net::HTTP
    # headers, HTTParty::Response::Headers, a Hash, or a FetchResponse.
    def validators_from(headers)
      return {} if headers.nil?
      return headers.validators if headers.is_a?(FetchResponse)

      pairs = {}
      if headers.respond_to?(:get_fields)
        %w[etag last-modified].each do |name|
          fields = headers.get_fields(name)
          pairs[name] = fields.first if fields && !fields.empty?
        end
      elsif headers.respond_to?(:to_hash)
        headers.to_hash.each_pair do |name, raw|
          key = name.to_s.downcase.tr('_', '-')
          next unless VALIDATOR_NAMES.include?(key) || key.start_with?('x-')

          pairs[key] = raw.is_a?(Array) ? raw.first : raw
        end
      elsif headers.respond_to?(:each_pair)
        headers.each_pair do |name, raw|
          key = name.to_s.downcase.tr('_', '-')
          next unless VALIDATOR_NAMES.include?(key) || key.start_with?('x-')

          pairs[key] = raw.is_a?(Array) ? raw.first : raw
        end
      end

      normalize_validator(pairs)
    end

    def header_value(headers, name)
      return nil if headers.nil?

      if headers.respond_to?(:get_fields)
        fields = headers.get_fields(name)
        fields && fields.first
      elsif headers.respond_to?(:to_hash)
        hash = headers.to_hash
        key = hash.keys.find { |candidate| candidate.to_s.casecmp?(name.to_s) }
        value = key && hash[key]
        value.is_a?(Array) ? value.first : value
      elsif headers.respond_to?(:[])
        headers[name] || headers[name.to_s] || headers[name.to_s.downcase]
      end
    end

    # Conditional headers are derived from the exact evidence being revalidated.
    def conditional_headers(evidence)
      Conditional.request(evidence)
    end

    def release_from_response(response, fallback = nil)
      explicit = if response.respond_to?(:release) && response.release
        response.release
      else
        %w[x-release x-report-release x-catalog-release release].each do |name|
          value = header_value(response.headers, name)
          return value unless value.nil? || value.to_s.strip.empty?
        end
        nil
      end

      explicit.nil? || explicit.to_s.strip.empty? ? fallback : explicit.to_s.strip
    end

    def canonical_section_body(section)
      return '' if section.nil? || section.header.nil?

      CSV.generate do |csv|
        csv << section.header
        section.rows.each do |row|
          csv << section.header.map { |name| row[name] }
        end
      end
    end

    def validator_digest(validator)
      Digest::SHA256.hexdigest(JSON.generate(normalize_validator(validator)))
    end

    def catalog(source = nil, **options)
      return source if source.is_a?(Catalog)

      if source.respond_to?(:read)
        source = source.read
      end

      if source.is_a?(String)
        Catalog.from_csv(source, **options)
      elsif source.respond_to?(:to_hash)
        Catalog.from_hash(source.to_hash, **options)
      elsif source.nil? && !options.empty?
        Catalog.from_hash(options)
      else
        Catalog.new(entries: Array(source), **options)
      end
    end

    def engine(catalog_source = nil, store: nil, fetcher: nil, **options)
      Engine.new(catalog: catalog(catalog_source, **options), store: store, fetcher: fetcher)
    end

    def fetch(catalog_source = nil, fetcher:, store: nil, only_outstanding: false, **options)
      engine(catalog_source, store: store, fetcher: fetcher, **options)
        .fetch(only_outstanding: only_outstanding)
    end
  end
end

require 'httparty/reporting/conditional'
require 'httparty/reporting/evidence'
require 'httparty/reporting/evidence_store'
require 'httparty/reporting/catalog'
require 'httparty/reporting/fetch_response'
require 'httparty/reporting/table_parser'
require 'httparty/reporting/request_ledger'
require 'httparty/reporting/receipt'
require 'httparty/reporting/receipt_book'
require 'httparty/reporting/summary'
require 'httparty/reporting/engine'
require 'httparty/reporting/http_fetcher'
