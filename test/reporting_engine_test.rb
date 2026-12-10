# frozen_string_literal: true

require_relative 'reporting_test_helper'

class ReportingEngineTest < Minitest::Test
  include ReportingTestSupport

  A_URL = 'https://reports.example.com/a.csv'
  B_URL = 'https://reports.example.com/b.csv'

  def setup
    @store = HTTParty::Reporting::EvidenceStore.new
  end

  def engine(entries, fetcher, release: 'v2', summary_release: nil, store: @store)
    HTTParty::Reporting::Engine.new(
      catalog: catalog(entries, release: release, summary_release: summary_release),
      store: store,
      fetcher: fetcher
    )
  end

  def two_region_entries
    [
      { region: 'A', url: A_URL },
      { region: 'B', url: B_URL }
    ]
  end

  # A valid 304 reuses the stored v2 body and proves nothing new about rows.
  def test_304_reuses_only_the_body_whose_validator_was_sent
    v2_a = evidence(region: 'A', release: 'v2', url: A_URL, body: csv([[1, 10], [2, 20]]), etag: 'a-v2')
    @store.put(v2_a)

    result = engine(
      [{ region: 'A', url: A_URL }],
      fetcher([Response.new(status: 304, headers: { 'ETag' => 'a-v2' })])
    ).fetch

    receipt = result.receipt_for('A')
    assert_equal :reused, receipt.state
    assert receipt.delivered?
    assert_equal 2, receipt.evidence.row_count
    assert_equal v2_a.digest, receipt.evidence.digest
    assert_equal 'a-v2', result.ledger.last[:conditional]['If-None-Match']
    assert_equal v2_a.identity, result.ledger.last[:reused_evidence]
  end

  # The first conditional request still confirms v1 even after the catalog
  # names v2. A v1 body is never promoted to v2 just because a 304 arrived.
  def test_expired_304_confirms_v1_without_upgrading_it_to_v2
    v1_a = evidence(region: 'A', release: 'v1', url: A_URL, body: csv((1..8).map { |id| [id, id] }), etag: 'a-v1')
    @store.put(v1_a)

    result = engine(
      [{ region: 'A', url: A_URL }],
      fetcher([Response.new(status: 304, headers: { 'ETag' => 'a-v1' })])
    ).poll

    receipt = result.receipt_for('A')
    assert_equal :stale, receipt.state
    refute receipt.delivered?
    assert_equal 'v1', receipt.evidence.release
    assert_equal 'v1 body, not v2', receipt.reason.sub('304 reused ', '')
    refute result.confirmed?('A')
    assert_equal ['A'], result.outstanding_regions
    assert_equal false, result.confirmation_states['A']
    assert_equal 'a-v1', result.ledger.last[:conditional]['If-None-Match']
    assert_equal :unconfirmed, result.ledger.last[:outcome]
  end

  # After the stale attempt, the next poll must go unconditional rather than
  # resend the same v1 validator forever.
  def test_poll_drops_a_stale_validator_after_the_first_304
    @store.put(evidence(region: 'A', release: 'v1', url: A_URL, body: csv([[1, 1]]), etag: 'a-v1'))

    requests = []
    fetcher = lambda do |url, headers, _regions|
      requests << headers
      if headers.empty?
        Response.new(status: 200, body: csv([[1, 2]]), headers: { 'ETag' => 'a-v2' })
      else
        Response.new(status: 304, headers: { 'ETag' => 'a-v1' })
      end
    end

    result = engine([{ region: 'A', url: A_URL }], fetcher)
    2.times { result.poll }

    assert_equal [{ 'If-None-Match' => 'a-v1' }, {}], requests
    assert result.confirmed?('A')
    assert_equal 'v2', result.receipt_for('A').evidence.release
    assert_empty result.outstanding_regions
    assert_equal false, result.ledger.entries.last[:before]['A']
    assert_equal true, result.ledger.entries.last[:after]['A']
  end

  # A compliant empty v2 body is a real zero, not a missing delivery.
  def test_v2_empty_table_is_a_compliant_zero
    result = engine(
      [{ region: 'A', url: A_URL }],
      fetcher([Response.new(status: 200, body: "id,amount\n", headers: { 'ETag' => 'a-v2' })])
    ).poll

    receipt = result.receipt_for('A')
    assert_equal :empty, receipt.state
    assert receipt.delivered?
    assert receipt.empty?
    assert_equal 0, receipt.evidence.row_count
    assert result.confirmed?('A')
  end

  # B can publish first while A still shows the old eight rows. The group
  # summary stays deferred until A has a v2 body.
  def test_b_publishes_before_a_while_summary_is_deferred
    @store.put(evidence(region: 'A', release: 'v1', url: A_URL, body: csv((1..8).map { |id| [id, id] }), etag: 'a-v1'))

    routes = {
      B_URL => Response.new(status: 200, body: csv([[1, 10], [2, 20], [3, 30]]), headers: { 'ETag' => 'b-v2' }),
      A_URL => Response.new(status: 304, headers: { 'ETag' => 'a-v1' })
    }

    result = engine(two_region_entries, by_url(routes))
    result.poll

    assert_equal true, result.confirmation_states['B']
    assert_equal false, result.confirmation_states['A']
    assert_equal :deferred, result.summary.state
    refute result.summary.signed?
    assert_equal 8, result.receipt_for('A').evidence.row_count
    assert_equal 3, result.receipt_for('B').evidence.row_count
    assert_equal ['A'], result.outstanding_regions
  end

  # A marker without a body can be revalidated forever and still cannot
  # deliver rows; the receipt says so explicitly.
  def test_marker_only_evidence_cannot_be_replaced_by_304
    marker(@store, region: 'A', release: 'v2', url: A_URL, etag: 'a-v2')

    result = engine(
      [{ region: 'A', url: A_URL }],
      fetcher([Response.new(status: 304, headers: { 'ETag' => 'a-v2' })])
    ).fetch

    receipt = result.receipt_for('A')
    assert_equal :marker_only, receipt.state
    refute receipt.delivered?
    assert receipt.marker_only?
    assert_nil receipt.evidence.body_digest
    refute result.confirmed?('A')
    assert_equal 'a-v2', result.ledger.last[:conditional]['If-None-Match']
    assert_nil result.ledger.last[:reused_evidence][:body_digest]
  end

  # Once a stale 304 has been seen, the next poll opens only the unconfirmed
  # region; a confirmed sibling is left alone.
  def test_repeated_poll_opens_only_the_outstanding_region
    @store.put(evidence(region: 'A', release: 'v1', url: A_URL, body: csv([[1, 1]]), etag: 'a-v1'))

    requests = []
    fetcher = lambda do |url, _headers, regions|
      requests << [url, regions]
      case requests.length
      when 1
        Response.new(status: 304, headers: { 'ETag' => 'a-v1' })
      when 2
        Response.new(status: 200, body: csv([[1, 10]]), headers: { 'ETag' => 'b-v2' })
      else
        Response.new(status: 200, body: csv([[1, 2]]), headers: { 'ETag' => 'a-v2' })
      end
    end

    result = engine(two_region_entries, fetcher)
    3.times { result.poll }

    assert_equal [[B_URL, ['B']], [A_URL, ['A']], [A_URL, ['A']]].sort, requests.sort
    assert result.confirmed?('A')
    assert result.confirmed?('B')
    assert_empty result.outstanding_regions
  end

  # Two regions sharing one address need explicit section declarations. A
  # response that declares only A gives A a receipt and leaves B outstanding.
  def test_shared_address_delivers_only_the_declared_section
    entries = [
      { region: 'A', url: A_URL },
      { region: 'B', url: A_URL }
    ]

    body = "region,id,amount\nA,1,10\nA,2,20\n"
    result = engine(
      entries,
      fetcher([
        Response.new(status: 200, body: body, headers: { 'ETag' => 'shared-v2' }),
        Response.new(status: 200, body: "region,id,amount\nB,3,30\nB,4,40\n", headers: { 'ETag' => 'shared-v2' })
      ])
    )
    2.times { result.poll }

    a = result.receipt_for('A')
    b = result.receipt_for('B')

    assert a.delivered?
    assert b.delivered?
    assert_equal 2, a.evidence.row_count
    assert_equal 2, b.evidence.row_count
    refute_equal a.evidence.digest, b.evidence.digest
    assert_equal 'A', a.evidence.metadata[:section]
    assert_equal 'B', b.evidence.metadata[:section]

    first, second = result.ledger.entries
    assert_equal ['A'], first[:receipts]
    assert_equal ['B'], second[:receipts]
    refute_includes first[:receipts], 'B'
  end

  # A shared response with no region column must not hand all rows to both
  # regions. Without a declaration there is no valid per-region receipt.
  def test_shared_address_without_declaration_delivers_nothing
    entries = [
      { region: 'A', url: A_URL },
      { region: 'B', url: A_URL }
    ]

    result = engine(
      entries,
      fetcher([Response.new(status: 200, body: csv([[1, 10]]), headers: { 'ETag' => 'shared' })])
    ).poll

    assert_equal :undeclared, result.receipt_for('A').state
    assert_equal :undeclared, result.receipt_for('B').state
    refute result.receipt_for('A').delivered?
    refute result.receipt_for('B').delivered?
    assert_equal %w[A B], result.outstanding_regions
  end

  # A summary is signed only when both regions cite bodies from one release.
  def test_summary_signs_only_when_both_regions_share_the_release
    @store.put(evidence(region: 'A', release: 'v2', url: A_URL, body: csv([[1, 10]]), etag: 'a-v2'))
    @store.put(evidence(region: 'B', release: 'v2', url: B_URL, body: csv([[2, 20]]), etag: 'b-v2'))

    result = engine(two_region_entries, fetcher([])).poll

    assert result.summary.signed?
    assert_equal 'v2', result.summary.release
    assert_equal %w[A B], result.summary.citations.keys.sort
    result.summary.citations.each_value { |citation| assert_equal 'v2', citation[:release] }
  end

  # A compliant empty table for A cannot be joined to B's old v1 body to
  # manufacture a v2 summary.
  def test_empty_section_cannot_be_joined_with_an_old_body
    @store.put(evidence(region: 'B', release: 'v1', url: B_URL, body: csv([[1, 1]]), etag: 'b-v1'))

    routes = {
      A_URL => Response.new(status: 200, body: csv([]), headers: { 'ETag' => 'a-v2' }),
      B_URL => Response.new(status: 304, headers: { 'ETag' => 'b-v1' })
    }

    result = engine(two_region_entries, by_url(routes)).poll

    assert_equal :deferred, result.summary.state
    refute result.summary.signed?
    assert_equal 'v2', result.receipt_for('A').evidence.release
    assert_equal 'v1', result.receipt_for('B').evidence.release
    assert result.receipt_for('B').stale?
    assert_equal ['B'], result.outstanding_regions
  end

  # An expired 304 for a shared address still has to name the actual body it
  # reused. Each region keeps its own stored section, so A's body is never
  # shown as B's evidence.
  def test_expired_shared_304_reports_the_actual_reused_evidence
    entries = [
      { region: 'A', url: A_URL },
      { region: 'B', url: A_URL }
    ]
    a_v1 = evidence(region: 'A', release: 'v1', url: A_URL, body: "region,id,amount\nA,1,10\n", etag: 'v1')
    b_v2 = evidence(region: 'B', release: 'v2', url: A_URL, body: "region,id,amount\nB,2,20\n", etag: 'v2')
    @store.put(a_v1)
    @store.put(b_v2)

    result = engine(
      entries,
      fetcher([Response.new(status: 304, headers: { 'ETag' => 'v2' })])
    ).fetch

    a = result.receipt_for('A')
    b = result.receipt_for('B')

    assert_equal :stale, a.state
    assert_equal 'v1', a.evidence.release
    assert_equal a_v1.digest, a.evidence.digest
    assert_equal :reused, b.state
    assert_equal 'v2', b.evidence.release
    assert_equal b_v2.digest, b.evidence.digest
    refute_equal a.evidence.digest, b.evidence.digest
    refute result.confirmed?('A')
    assert result.confirmed?('B')
  end

  # Every ledger entry identifies the evidence behind the conditional headers
  # and the region confirmation before/after the result.
  def test_ledger_records_the_evidence_and_confirmation_transitions
    @store.put(evidence(region: 'A', release: 'v2', url: A_URL, body: csv([[1, 10]]), etag: 'a-v2'))

    result = engine(
      [{ region: 'A', url: A_URL }],
      fetcher([Response.new(status: 304, headers: { 'ETag' => 'a-v2' })])
    ).fetch

    entry = result.ledger.last
    assert_equal 1, entry[:sequence]
    assert_equal A_URL, entry[:url]
    assert_equal 304, entry[:status]
    assert_equal({ 'If-None-Match' => 'a-v2' }, entry[:conditional])
    assert_equal 'a-v2', entry[:evidence][:validator]['etag']
    assert_equal true, entry[:before]['A']
    assert_equal true, entry[:after]['A']
    assert_empty entry[:outstanding]
    assert_equal :confirmed, entry[:outcome]
  end

  # A 304 for a shared address cannot silently give a region another
  # region's confirmation.
  def test_shared_304_does_not_cross_confirm_regions
    entries = [
      { region: 'A', url: A_URL },
      { region: 'B', url: A_URL }
    ]
    @store.put(evidence(region: 'A', release: 'v2', url: A_URL, body: "region,id,amount\nA,1,10\n", etag: 'a-v2'))

    result = engine(
      entries,
      fetcher([Response.new(status: 304, headers: { 'ETag' => 'a-v2' })])
    ).fetch

    assert result.confirmed?('A')
    refute result.confirmed?('B')
    assert_equal :reused, result.receipt_for('A').state
    refute result.receipt_for('B').delivered?
  end

  # Different releases in one catalog already cannot agree on a summary.
  def test_mixed_release_catalog_cannot_produce_a_summary
    entries = [
      { region: 'A', url: A_URL, release: 'v2' },
      { region: 'B', url: B_URL, release: 'v3' }
    ]
    @store.put(evidence(region: 'A', release: 'v2', url: A_URL, body: csv([[1, 1]]), etag: 'a-2'))
    @store.put(evidence(region: 'B', release: 'v3', url: B_URL, body: csv([[2, 2]]), etag: 'b-3'))

    result = engine(entries, fetcher([]), release: 'v2').poll

    refute result.summary.signed?
    assert_equal :mixed, result.summary.state
    assert_includes result.summary.reason, 'more than one release'
  end

  # One region may be settled before the other. B was confirmed in an earlier
  # poll, so the final poll opens A only and the summary then cites both v2
  # bodies.
  def test_single_region_delivery_is_possible_before_group_completion
    entries = [
      { region: 'A', url: A_URL },
      { region: 'B', url: B_URL }
    ]
    @store.put(evidence(region: 'B', release: 'v2', url: B_URL, body: csv([[2, 20]]), etag: 'b-v2'))

    result = engine(
      entries,
      fetcher([Response.new(status: 200, body: csv([[1, 10]]), headers: { 'ETag' => 'a-v2' })])
    ).poll

    assert result.summary.signed?
    assert result.receipt_for('A').delivered?
    assert result.receipt_for('B').delivered?
    assert_equal 1, result.ledger.length
    assert_equal ['A'], result.ledger.last[:regions]
  end
end
