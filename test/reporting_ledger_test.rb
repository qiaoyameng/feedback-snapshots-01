# frozen_string_literal: true

require_relative 'reporting_test_helper'

class ReportingLedgerTest < Minitest::Test
  include ReportingTestSupport

  def test_ledger_is_append_only_and_ordered
    ledger = HTTParty::Reporting::RequestLedger.new
    ledger.append(sequence: 1, url: 'u', status: 304)
    ledger.append(sequence: 2, url: 'u', status: 200)

    assert_equal [1, 2], ledger.entries.map { |entry| entry[:sequence] }
    assert_equal 2, ledger.length
  end

  def test_ledger_filters_by_region_and_url
    ledger = HTTParty::Reporting::RequestLedger.new
    ledger.append(sequence: 1, url: 'a', regions: %w[A], status: 304)
    ledger.append(sequence: 2, url: 'b', regions: %w[B], status: 200)

    assert_equal 1, ledger.for_region('a').length
    assert_equal 1, ledger.for_url('b').length
  end

  def test_ledger_entries_are_frozen_snapshots
    ledger = HTTParty::Reporting::RequestLedger.new
    ledger.append(sequence: 1, url: 'u', regions: %w[A], status: 304, conditional: { 'If-None-Match' => 'x' })

    assert ledger.entries.first.frozen?
    assert_raises(FrozenError) { ledger.entries.first[:status] = 200 }
    assert_equal 'x', ledger.to_a.first[:conditional]['If-None-Match']
  end
end

class ReportingHttpFetcherTest < Minitest::Test
  StubRequest = Struct.new(:path)
  StubResponse = Struct.new(:code, :body, :headers, :request)

  class StubClient
    attr_reader :calls

    def initialize(responses)
      @responses = responses
      @calls = []
    end

    def get(url, options = {})
      @calls << [url, options]
      StubResponse.new(*@responses.shift)
    end
  end

  def test_http_fetcher_sends_conditional_headers
    client = StubClient.new([[304, '', { 'ETag' => 'a' }, StubRequest.new('u')]])
    fetcher = HTTParty::Reporting::HttpFetcher.new(client)

    response = fetcher.call('u', { 'If-None-Match' => 'a' }, %w[A])

    assert response.not_modified?
    assert_equal({ 'If-None-Match' => 'a' }, client.calls.first[1][:headers])
  end
end
