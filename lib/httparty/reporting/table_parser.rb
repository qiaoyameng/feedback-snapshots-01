# frozen_string_literal: true

require 'csv'

module HTTParty
  module Reporting
    # A catalog body can contain one section per region. A region section is
    # addressed by a header cell (for example a first CSV column named
    # "region") or by an explicit section attribute.
    #
    # Bodies without a region column belong to a single catalogued region.
    # A shared address with several regions requires explicit declarations so
    # one region's rows can never be handed to another.
    class TableParser
      Section = Struct.new(:region, :rows, :header, :declared, :digest, keyword_init: true)

      attr_reader :text, :header, :rows

      def initialize(text)
        @text = text.to_s
        @table = parse(@text)
        @header = @table.headers.compact.map(&:to_s)
        @raw_rows = @table.map(&:to_h)
        @rows = @raw_rows
      end

      def self.section_header(headers, candidates = %w[region area zone section])
        headers.find { |header| candidates.include?(header.to_s.downcase) }
      end

      def region_header
        self.class.section_header(@header)
      end

      def sections
        return [] if @raw_rows.empty?

        region_column = region_header
        if region_column
          @raw_rows.group_by { |row| row[region_column].to_s }.map do |region, rows|
            data_rows = rows.reject { |row| empty_marker_row?(row, region_column) }
            Section.new(
              region: region,
              rows: data_rows,
              header: @header,
              declared: !region.strip.empty?,
              digest: section_digest(region_column, data_rows)
            )
          end
        else
          [Section.new(
            region: nil,
            rows: @raw_rows,
            header: @header,
            declared: false,
            digest: section_digest(nil, @raw_rows)
          )]
        end
      end

      def sections_for(regions, declared_only: false)
        wanted = regions.map { |region| Reporting.region_key(region) }
        result = {}

        if region_header
          sections.each do |section|
            next unless section.declared

            key = Reporting.region_key(section.region)
            result[key] = section if wanted.include?(key)
          end
        elsif wanted.length == 1 && !declared_only && !@raw_rows.empty?
          result[wanted.first] = sections.first
        end

        result
      end

      def row_count
        @raw_rows.length
      end

      def empty?
        @rows.empty?
      end

      private

      def parse(text)
        return empty_table if text.strip.empty?

        table = CSV.parse(text, headers: true)
        return table if table.headers

        empty_table
      end

      def empty_table
        CSV.parse('', headers: true)
      end

      # A region row whose other cells are all blank declares a compliant
      # empty section without manufacturing a data row.
      def empty_marker_row?(row, region_column)
        row.reject { |key, _value| key.to_s == region_column }.all? do |_key, value|
          value.nil? || value.to_s.strip.empty?
        end
      end

      def section_digest(region_column, rows)
        payload = [region_column].compact
        rows.each { |row| payload << row.to_h }
        Digest::SHA256.hexdigest(JSON.generate(payload))
      end
    end
  end
end
