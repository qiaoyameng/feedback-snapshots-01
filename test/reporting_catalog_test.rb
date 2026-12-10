# frozen_string_literal: true

require_relative 'reporting_test_helper'

class ReportingCatalogTest < Minitest::Test
  include ReportingTestSupport

  CSV_CATALOG = <<~CSV
    region,url,release
    A,https://reports.example.com/a.csv,v1
    B,https://reports.example.com/b.csv,v2
  CSV

  def test_catalog_accepts_a_csv_table
    catalog = HTTParty::Reporting::Catalog.from_csv(CSV_CATALOG)

    assert_equal %w[A B], catalog.regions
    assert_equal 'https://reports.example.com/a.csv', catalog.url_for('A')
    assert_equal 'v1', catalog.release_for('A')
    assert_equal 'v2', catalog.release_for('B')
    assert_equal %w[v1 v2], catalog.releases.sort
  end

  def test_catalog_global_release_is_a_fallback
    catalog = HTTParty::Reporting::Catalog.new(
      release: 'v2',
      entries: [
        { region: 'A', url: 'https://reports.example.com/a.csv' },
        { region: 'B', url: 'https://reports.example.com/b.csv' }
      ]
    )

    assert_equal 'v2', catalog.release_for('A')
    assert_equal 'v2', catalog.release_for('B')
    assert_equal 'v2', catalog.generation
  end

  def test_catalog_entry_release_overrides_the_global_release
    catalog = HTTParty::Reporting::Catalog.new(
      release: 'v2',
      entries: [{ region: 'A', url: 'https://reports.example.com/a.csv', release: 'v3' }]
    )

    assert_equal 'v3', catalog.release_for('A')
  end

  def test_shared_url_is_detected
    catalog = HTTParty::Reporting::Catalog.new(
      release: 'v2',
      entries: [
        { region: 'A', url: 'https://reports.example.com/shared.csv' },
        { region: 'B', url: 'https://reports.example.com/shared.csv' }
      ]
    )

    assert catalog.shared?
    assert_equal %w[A B], catalog.regions_for_url('https://reports.example.com/shared.csv')
  end

  def test_catalog_digest_changes_when_the_entries_change
    first = HTTParty::Reporting::Catalog.new(
      release: 'v2',
      entries: [{ region: 'A', url: 'u1' }, { region: 'B', url: 'u2' }]
    )
    second = HTTParty::Reporting::Catalog.new(
      release: 'v2',
      entries: [{ region: 'A', url: 'u1' }, { region: 'B', url: 'u3' }]
    )

    refute_equal first.digest, second.digest
  end
end

class ReportingTableParserTest < Minitest::Test
  def parse(text)
    HTTParty::Reporting::TableParser.new(text)
  end

  def test_header_only_body_is_empty
    assert parse("id,amount\n").empty?
    assert_equal 0, parse("id,amount\n").row_count
  end

  def test_completely_empty_body_is_empty
    assert parse('').empty?
  end

  def test_region_column_splits_sections
    text = "region,id,amount\nA,1,10\nA,2,20\nB,3,30\n"
    parser = parse(text)

    assert_equal %w[A B], parser.sections.map(&:region)
    assert_equal 2, parser.sections.first.rows.length
    assert_equal 1, parser.sections.last.rows.length
  end

  def test_blank_region_rows_are_not_data
    text = "region,id,amount\nA,1,10\nB,,\n"
    parser = parse(text)

    b = parser.sections.find { |section| section.region == 'B' }
    assert_equal 0, b.rows.length
  end

  def test_unknown_region_is_not_returned_for_a_declared_catalog_region
    text = "region,id,amount\nA,1,10\n"
    parser = parse(text)

    assert_empty parser.sections_for(%w[B], declared_only: true)
  end
end
