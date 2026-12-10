# frozen_string_literal: true

require_relative 'reporting_test_helper'

class ReportingSummaryTest < Minitest::Test
  include ReportingTestSupport

  CALLABLE_DIR = 'https://reports.example.com'

  def catalog_for(*regions, release: 'v2')
    HTTParty::Reporting::Catalog.new(
      release: release,
      entries: regions.map { |region| { region: region, url: "#{CALLABLE_DIR}/#{region.downcase}.csv" } }
    )
  end

  def receipt(region, evidence, release: 'v2', state: :details, status: 200)
    HTTParty::Reporting::Receipt.new(
      region: region,
      release: release,
      url: "#{CALLABLE_DIR}/#{region.downcase}.csv",
      status: status,
      evidence: evidence,
      state: state
    )
  end

  def test_summary_defers_when_a_region_is_not_delivered
    a = evidence(region: 'A', release: 'v2', url: "#{CALLABLE_DIR}/a.csv", body: csv([[1, 1]]), etag: 'a')
    summary = HTTParty::Reporting::Summary.build(
      catalog_for('A', 'B'),
      [receipt('A', a), receipt('B', nil, state: :unconfirmed, status: 304)]
    )

    assert summary.deferred?
    refute summary.signed?
    assert_includes summary.reason, 'B'
    assert_nil summary.digest
  end

  def test_summary_signs_and_cites_both_bodies
    a = evidence(region: 'A', release: 'v2', url: "#{CALLABLE_DIR}/a.csv", body: csv([[1, 1]]), etag: 'a')
    b = evidence(region: 'B', release: 'v2', url: "#{CALLABLE_DIR}/b.csv", body: csv([[2, 2]]), etag: 'b')

    summary = HTTParty::Reporting::Summary.build(
      catalog_for('A', 'B'),
      [receipt('A', a), receipt('B', b)]
    )

    assert summary.signed?
    assert_equal %w[A B], summary.citations.keys.sort
    assert_equal 'v2', summary.citations['A'][:release]
    assert_equal 'v2', summary.citations['B'][:release]
    assert_equal a.digest, summary.citations['A'][:digest]
    assert_equal b.digest, summary.citations['B'][:digest]
    refute_nil summary.digest
  end

  def test_summary_rejects_mixed_generations_even_when_both_are_complete
    a = evidence(region: 'A', release: 'v2', url: "#{CALLABLE_DIR}/a.csv", body: csv([[1, 1]]), etag: 'a')
    b = evidence(region: 'B', release: 'v3', url: "#{CALLABLE_DIR}/b.csv", body: csv([[2, 2]]), etag: 'b')

    summary = HTTParty::Reporting::Summary.build(
      catalog_for('A', 'B', release: 'v2'),
      [receipt('A', a, release: 'v2'), receipt('B', b, release: 'v3')]
    )

    refute summary.signed?
    assert_equal :deferred, summary.state
  end

  def test_summary_signature_is_stable_for_the_same_bodies
    a = evidence(region: 'A', release: 'v2', url: "#{CALLABLE_DIR}/a.csv", body: csv([[1, 1]]), etag: 'a')
    b = evidence(region: 'B', release: 'v2', url: "#{CALLABLE_DIR}/b.csv", body: csv([[2, 2]]), etag: 'b')

    first = HTTParty::Reporting::Summary.build(catalog_for('A', 'B'), [receipt('A', a), receipt('B', b)])
    second = HTTParty::Reporting::Summary.build(catalog_for('A', 'B'), [receipt('A', a), receipt('B', b)])

    assert_equal first.digest, second.digest
  end

  def test_summary_signature_changes_when_a_body_changes
    a = evidence(region: 'A', release: 'v2', url: "#{CALLABLE_DIR}/a.csv", body: csv([[1, 1]]), etag: 'a')
    b1 = evidence(region: 'B', release: 'v2', url: "#{CALLABLE_DIR}/b.csv", body: csv([[2, 2]]), etag: 'b1')
    b2 = evidence(region: 'B', release: 'v2', url: "#{CALLABLE_DIR}/b.csv", body: csv([[3, 3]]), etag: 'b2')

    first = HTTParty::Reporting::Summary.build(catalog_for('A', 'B'), [receipt('A', a), receipt('B', b1)])
    second = HTTParty::Reporting::Summary.build(catalog_for('A', 'B'), [receipt('A', a), receipt('B', b2)])

    refute_equal first.digest, second.digest
  end
end
