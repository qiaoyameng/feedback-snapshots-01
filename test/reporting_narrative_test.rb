# frozen_string_literal: true

require_relative 'reporting_test_helper'

# End-to-end narratives from the catalog cases. Each test drives the public
# engine API with a scripted downloader and asserts the observable receipts,
# confirmation states, ledger and summary.
class ReportingNarrativeTest < Minitest::Test
  include ReportingTestSupport

  A_URL = 'https://reports.example.com/a.csv'
  B_URL = 'https://reports.example.com/b.csv'

  def catalog(entries, release: 'v2')
    HTTParty::Reporting::Catalog.new(entries: entries, release: release)
  end

  def engine(catalog, fetcher, store: HTTParty::Reporting::EvidenceStore.new)
    HTTParty::Reporting::Engine.new(catalog: catalog, store: store, fetcher: fetcher)
  end

  def a_and_b
    [
      { region: 'A', url: A_URL },
      { region: 'B', url: B_URL }
    ]
  end

  def test_b_publishes_first_then_a_v2_empty_section
    store = HTTParty::Reporting::EvidenceStore.new
    store.put(evidence(region: 'A', release: 'v1', url: A_URL, body: csv((1..8).map { |id| [id, id] }), etag: 'a-v1'))

    script = {
      B_URL => Response.new(status: 200, body: csv([[1, 10], [2, 20], [3, 30]]), headers: { 'ETag' => 'b-v2' }),
      A_URL => Response.new(status: 304, headers: { 'ETag' => 'a-v1' })
    }

    result = engine(catalog(a_and_b), ->(url, _headers, _regions) { script[url] }, store: store)

    result.poll
    assert_equal true, result.confirmation_states['B']
    assert_equal false, result.confirmation_states['A']
    assert_equal :deferred, result.summary.state
    refute result.summary.signed?
    assert_equal 3, result.receipt_for('B').evidence.row_count

    script[A_URL] = Response.new(status: 200, body: "id,amount\n", headers: { 'ETag' => 'a-v2' })
    result.poll

    a = result.receipt_for('A')
    assert_equal :empty, a.state
    assert a.empty?
    assert result.confirmed?('A')
    assert result.summary.signed?
    assert_equal 'v2', result.summary.citations['A'][:release]
    assert_equal 'v2', result.summary.citations['B'][:release]
    assert_empty result.outstanding_regions
  end

  def test_final_v2_zero_for_a_is_a_compliant_zero_after_old_rows
    store = HTTParty::Reporting::EvidenceStore.new
    store.put(evidence(region: 'A', release: 'v1', url: A_URL, body: csv((1..8).map { |id| [id, id] }), etag: 'a-v1'))

    script = [
      Response.new(status: 304, headers: { 'ETag' => 'a-v1' }),
      Response.new(status: 200, body: "id,amount\n", headers: { 'ETag' => 'a-v2' })
    ]

    result = engine(
      catalog([{ region: 'A', url: A_URL }]),
      ->(_url, _headers, _regions) { script.shift },
      store: store
    )

    2.times { result.poll }

    receipt = result.receipt_for('A')
    assert_equal :empty, receipt.state
    assert receipt.delivered?
    assert receipt.empty?
    assert_equal 0, receipt.evidence.row_count
    assert result.confirmed?('A')
    assert_empty result.outstanding_regions
  end

  def test_poll_opens_only_unsettled_regions_after_b_publishes
    requested = []
    store = HTTParty::Reporting::EvidenceStore.new
    store.put(evidence(region: 'A', release: 'v1', url: A_URL, body: csv([[1, 1]]), etag: 'a-v1'))

    script = {
      B_URL => Response.new(status: 200, body: csv([[1, 10], [2, 20], [3, 30]]), headers: { 'ETag' => 'b-v2' }),
      A_URL => Response.new(status: 304, headers: { 'ETag' => 'a-v1' })
    }

    fetcher = lambda do |url, _headers, regions|
      requested << [url, regions]
      script[url]
    end

    result = engine(catalog(a_and_b), fetcher, store: store)
    result.poll

    assert_equal [[B_URL, ['B']], [A_URL, ['A']]].sort, requested.sort
    refute result.confirmed?('A')
    assert result.confirmed?('B')
    assert_equal ['A'], result.outstanding_regions
  end
end

