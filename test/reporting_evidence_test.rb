# frozen_string_literal: true

require_relative 'reporting_test_helper'

class ReportingEvidenceTest < Minitest::Test
  include ReportingTestSupport

  def store
    @store ||= HTTParty::Reporting::EvidenceStore.new
  end

  def test_marker_only_evidence_has_no_body_digest
    marker(store, region: 'A', release: 'v2', url: 'u', etag: 'a')

    evidence = store.latest('A')
    assert evidence.marker_only?
    refute evidence.complete?
    assert_nil evidence.body_digest
    assert_equal 'marker-A', evidence.digest
  end

  def test_complete_evidence_counts_rows
    evidence = HTTParty::Reporting::Evidence.new(
      region: 'A', release: 'v2', url: 'u',
      body: "id,amount\n1,10\n2,20\n", validator: { 'etag' => 'a' }
    )

    refute evidence.marker_only?
    assert evidence.complete?
    assert_equal 2, evidence.row_count
    assert_equal Digest::SHA256.hexdigest(evidence.body), evidence.body_digest
  end

  def test_complete_for_release_ignores_other_releases
    store.put(evidence(region: 'A', release: 'v1', url: 'u', body: csv([[1, 1]]), etag: 'a1'))
    store.put(evidence(region: 'A', release: 'v2', url: 'u', body: csv([[2, 2]]), etag: 'a2'))

    assert_equal 'v2', store.complete_for_release('A', 'v2').release
    assert_equal 'v1', store.complete_for_release('A', 'v1').release
    assert_nil store.complete_for_release('A', 'v3')
  end

  def test_confirmed_requires_a_complete_body
    marker(store, region: 'A', release: 'v2', url: 'u', etag: 'a')

    refute store.confirmed?('A', 'v2')
  end

  def test_region_names_are_case_and_whitespace_insensitive
    marker(store, region: ' a ', release: 'v2', url: 'u', etag: 'a')

    assert store.confirmed?('A', 'v2') == false
    refute_nil store.latest('A')
    assert_equal ' a ', store.latest('A').region
  end
end

class ReportingReceiptTest < Minitest::Test
  include ReportingTestSupport

  def test_receipt_states_are_explicit
    v1 = evidence(region: 'A', release: 'v1', url: 'u', body: csv([[1, 1]]), etag: 'a1')
    v2 = evidence(region: 'A', release: 'v2', url: 'u', body: csv([[2, 2]]), etag: 'a2')

    stale = HTTParty::Reporting::Receipt.new(
      region: 'A', release: 'v2', url: 'u', status: 304, evidence: v1, state: :stale
    )
    assert stale.stale?
    refute stale.delivered?

    reused = HTTParty::Reporting::Receipt.new(
      region: 'A', release: 'v2', url: 'u', status: 304, evidence: v2, state: :reused
    )
    assert reused.reused?
    assert reused.delivered?
  end

  def test_empty_receipt_is_delivered_but_a_compliant_zero
    empty = evidence(region: 'A', release: 'v2', url: 'u', body: "id,amount\n", etag: 'a2')
    receipt = HTTParty::Reporting::Receipt.new(
      region: 'A', release: 'v2', url: 'u', status: 200, evidence: empty
    )

    assert receipt.delivered?
    assert receipt.empty?
    refute receipt.details?
  end
end
