# frozen_string_literal: true

require "csv"
require "date"

require_relative "heading"

module Reconciliation
  # One actual column found on a source CSV: its literal heading cell,
  # column position and whether it is the formally approved original column
  # allowed to enter the official books.
  class SourceColumn
    attr_reader :index, :heading, :approved

    def initialize(index:, heading:, approved:)
      @index = index
      @heading = heading
      @approved = approved
      freeze
    end

    def letter
      self.class.letter_for(@index)
    end

    def header_coordinate
      "#{letter}1"
    end

    def display_heading
      @heading.display
    end

    def approved?
      @approved
    end

    def raw_heading
      @heading.raw
    end

    # 0-based column index to spreadsheet letters: 0 => A, 25 => Z, 26 => AA.
    def self.letter_for(index)
      letters = +""
      remaining = index
      loop do
        letters.prepend(("A".ord + (remaining % 26)).chr)
        remaining = remaining / 26 - 1
        break letters if remaining.negative?
      end
      letters
    end
  end

  # A single data cell, pinned to the original table coordinate so every
  # posted or pending value stays traceable to its source.
  class SourceCell
    attr_reader :column, :row_number, :value

    def initialize(column:, row_number:, value:)
      @column = column
      @row_number = row_number
      @value = value.nil? ? nil : value.dup.freeze
      freeze
    end

    def coordinate
      "#{@column.letter}#{@row_number}"
    end

    def raw_heading
      @column.raw_heading
    end

    def display_heading
      @column.display_heading
    end
  end

  # A received source document. The issue date may be nil, which the ledger
  # must surface as an issue-date-missing pending state rather than guessing.
  class SourceTable
    attr_reader :table_id, :supplier_id, :issue_date, :columns, :rows

    def initialize(table_id:, supplier_id:, issue_date:, columns:, rows:)
      @table_id = table_id.dup.freeze
      @supplier_id = supplier_id.dup.freeze
      @issue_date = normalize_date(issue_date)
      @columns = columns.freeze
      @rows = rows.freeze
      freeze
    end

    def issue_date_missing?
      @issue_date.nil?
    end

    def period
      return nil if @issue_date.nil?

      @issue_date.strftime("%Y-%m")
    end

    def approved_columns
      @columns.select(&:approved)
    end

    # Display heading => columns sharing that normalized identity.
    def collision_groups
      @columns.group_by(&:display_heading)
    end

    def each_cell
      return enum_for(:each_cell) unless block_given?

      @rows.each do |row|
        row.each { |cell| yield cell }
      end
    end

    # Build a table from CSV text, retaining quoted headings verbatim.
    #
    # +approved_header_coordinates+ lists header cells (for example ["B1"])
    # marking the approved original column when a display-normalized name
    # collides with another column. When omitted every column is treated as
    # approved, which is the normal single-heading case.
    def self.from_csv(table_id:, supplier_id:, issue_date:, csv_text:,
                      approved_header_coordinates: nil)
      parsed = CSV.parse(csv_text)
      header_row = parsed.first || []
      explicit = !approved_header_coordinates.nil?
      approved = Array(approved_header_coordinates).map(&:upcase)

      columns =
        header_row.each_with_index.map do |raw_heading, index|
          coordinate = "#{SourceColumn.letter_for(index)}1"
          is_approved = !explicit || approved.include?(coordinate)
          SourceColumn.new(index: index,
                           heading: Heading.new(raw_heading.to_s),
                           approved: is_approved)
        end

      rows =
        parsed[1..].to_a.each_with_index.map do |values, row_offset|
          row_number = row_offset + 2
          columns.map do |column|
            SourceCell.new(column: column,
                           row_number: row_number,
                           value: values[column.index])
          end
        end

      new(table_id: table_id,
          supplier_id: supplier_id,
          issue_date: issue_date,
          columns: columns,
          rows: rows)
    end

    def normalize_date(value)
      return nil if value.nil?

      value.is_a?(Date) ? value : Date.parse(value.to_s)
    end
  end
end
