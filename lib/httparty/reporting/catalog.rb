# frozen_string_literal: true

require 'csv'
require 'digest'
require 'json'

module HTTParty
  module Reporting
    # Maps each region to the CSV address and release declared by the catalog.
    #
    # An entry may override the catalog release. When two entries share an
    # address, responses for that address are merged and must declare the
    # region that owns each section.
    class Catalog
      Entry = Struct.new(:region, :url, :release, :metadata, keyword_init: true)

      attr_reader :entries, :release, :summary_release

      def initialize(entries:, release: nil, summary_release: nil, key: nil)
        @release = release.nil? ? nil : release.to_s
        @summary_release = summary_release.nil? ? nil : summary_release.to_s
        @key = key
        @entries = normalize_entries(entries)
      end

      def self.from_csv(text, release: nil, summary_release: nil, key: nil)
        table = CSV.parse(text.to_s, headers: true)
        headers = table.headers.compact.map(&:to_s)
        region_header = header_named(headers, 'region', 'area', 'zone', 'section')
        url_header = header_named(headers, 'url', 'address', 'href', 'csv')
        release_header = header_named(headers, 'release', 'version', 'generation')

        entries = table.map do |row|
          values = row.to_h
          region = region_header && values[region_header]
          url = url_header && values[url_header]
          next if region.to_s.strip.empty? || url.to_s.strip.empty?

          {
            region: region,
            url: url,
            release: release_header ? values[release_header] : nil,
            metadata: values
          }
        end.compact

        new(entries: entries, release: release, summary_release: summary_release, key: key)
      end

      def self.from_hash(source, release: nil, summary_release: nil, key: nil)
        source = source.transform_keys(&:to_sym) if source.respond_to?(:transform_keys)
        global_release = release || source[:release] || source[:version]
        summary = summary_release || source[:summary_release]
        entries = source[:entries] || source[:regions] || source[:sections]

        entries = if entries.respond_to?(:to_hash)
          entries.map { |region, value| entry_from_value(region, value) }
        else
          Array(entries)
        end

        new(entries: entries, release: global_release, summary_release: summary, key: key)
      end

      def self.header_named(headers, *names)
        headers.find { |header| names.include?(header.to_s.downcase) }
      end

      def self.entry_from_value(region, value)
        case value
        when String
          { region: region, url: value }
        when Hash
          { region: region }.merge(value)
        else
          if value.respond_to?(:url)
            { region: region, url: value.url, release: value.release }
          else
            { region: region, url: value.to_s }
          end
        end
      end

      def regions
        @entries.map(&:region).map(&:to_s)
      end

      def region_key(region)
        Reporting.region_key(region)
      end

      def entry_for(region)
        key = region_key(region)
        @entries.find { |entry| region_key(entry.region) == key }
      end

      def url_for(region)
        entry = entry_for(region)
        entry && entry.url.to_s
      end

      def release_for(region)
        entry = entry_for(region)
        return nil unless entry

        value = entry.release.to_s.strip
        value.empty? ? @release : value
      end

      def releases
        @entries.map { |entry| release_for(entry.region) }.compact.uniq
      end

      def common_release
        values = @entries.map { |entry| release_for(entry.region) }
        return nil if values.empty? || values.any? { |value| value.nil? }

        values.uniq.length == 1 ? values.first : nil
      end

      def generation
        @summary_release || common_release || @release
      end

      # True when the catalog itself names more than one release. Such a
      # catalog can never produce a single signed summary.
      def mixed_releases?
        releases.length > 1
      end

      def urls
        @entries.map { |entry| entry.url.to_s }.uniq
      end

      def grouped_by_url
        @entries.group_by { |entry| entry.url.to_s }
      end

      def shared_url?(url)
        grouped_by_url[url.to_s].to_a.length > 1
      end

      def regions_for_url(url)
        grouped_by_url[url.to_s].to_a.map { |entry| entry.region.to_s }
      end

      def shared?
        grouped_by_url.any? { |_url, entries| entries.length > 1 }
      end

      def summary?
        regions.length > 1
      end

      def key
        @key
      end

      def digest
        payload = @entries.sort_by { |entry| region_key(entry.region) }.map do |entry|
          [entry.region.to_s, entry.url.to_s, release_for(entry.region)]
        end
        Digest::SHA256.hexdigest(JSON.generate(payload))
      end

      def to_h
        {
          release: @release,
          summary_release: @summary_release,
          regions: @entries.map do |entry|
            {
              region: entry.region.to_s,
              url: entry.url.to_s,
              release: release_for(entry.region),
              metadata: entry.metadata
            }
          end
        }
      end

      private

      def normalize_entries(values)
        Array(values).map do |source|
          if source.is_a?(Entry)
            Entry.new(
              region: source.region.to_s,
              url: source.url.to_s,
              release: source.release,
              metadata: source.metadata || {}
            )
          else
            hash = source.respond_to?(:to_hash) ? source.to_hash : {}
            hash = hash.transform_keys(&:to_sym) if hash.respond_to?(:transform_keys)
            region = hash[:region] || hash[:area] || hash[:zone]
            url = hash[:url] || hash[:address] || hash[:href]
            raise ArgumentError, 'catalog entries need a region and a url' if region.nil? || url.nil?

            Entry.new(
              region: region.to_s,
              url: url.to_s,
              release: hash[:release] || hash[:version] || hash[:generation],
              metadata: hash[:metadata] || hash
            )
          end
        end
      end
    end
  end
end
