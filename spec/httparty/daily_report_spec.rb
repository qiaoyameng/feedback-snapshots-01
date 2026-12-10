require 'spec_helper'

RSpec.describe HTTParty::DailyReport do
  # Helper methods live in a module that is mixed into the example context.
  module ReportSpecHelpers
    Request = Struct.new(:url, :headers, keyword_init: true)

    def raw_response(code: 200, body: '', headers: {})
      response = Net::HTTPResponse::CODE_TO_OBJ[code.to_s].new('1.1', code.to_s, 'x')
      response.instance_variable_set(:@body, body)
      response.instance_variable_set(:@read, true)
      headers.each { |name, value| response[name] = value }
      response
    end

    def rows(count, region, offset = 0)
      (1..count).map { |index| { 'id' => offset + index, 'region' => region } }
    end

    def json_rows(count, region, offset = 0)
      JSON.generate('rows' => rows(count, region, offset))
    end

    def south_headers(extra = {})
      {
        'Content-Type' => 'application/json',
        'ETag' => '"south-v1"',
        'Cache-Control' => 'max-age=300',
        'X-Report-Region' => 'south',
        'X-Report-Total' => '5',
        'X-Report-Id' => 'south-5',
        'X-Report-Batch' => '2026-12-11'
      }.merge(extra)
    end

    def north_headers(extra = {})
      {
        'Content-Type' => 'application/json',
        'ETag' => '"north-v1"',
        'Cache-Control' => 'max-age=300',
        'X-Report-Region' => 'north',
        'X-Report-Total' => '8',
        'X-Report-Id' => 'north-8',
        'X-Report-Batch' => '2026-12-11'
      }.merge(extra)
    end
  end

  include ReportSpecHelpers

  # A tiny transport that records requests and returns canned responses, so the
  # conditional-cache behaviour can be checked without a network.
  class FakeReportTransport
    attr_reader :requests

    def initialize
      @requests = []
      @routes = {}
    end

    def on(url, &block)
      @routes[url] = block
    end

    def call(url, options = {})
      request = ReportSpecHelpers::Request.new(url: url, headers: options[:headers] || {})
      @requests << request
      @routes.fetch(url).call(request)
    end

    def count(url)
      @requests.count { |request| request.url == url }
    end
  end

  let(:south_url) { 'https://reports.example.com/daily/south' }
  let(:north_url) { 'https://reports.example.com/daily/north' }
  let(:legacy_url) { 'https://reports.example.com/daily/legacy' }
  let(:clock_state) { { at: Time.utc(2026, 12, 11, 9, 0, 0) } }
  let(:clock) { -> { clock_state[:at] } }
  let(:transport) { FakeReportTransport.new }
  let(:report) do
    HTTParty::DailyReport.new(
      transport: ->(url, options) { transport.call(url, options) },
      clock: clock
    )
  end

  def south_headers(extra = {})
    {
      'Content-Type' => 'application/json',
      'ETag' => '"south-v1"',
      'Cache-Control' => 'max-age=300',
      'X-Report-Region' => 'south',
      'X-Report-Total' => '5',
      'X-Report-Id' => 'south-5',
      'X-Report-Batch' => '2026-12-11'
    }.merge(extra)
  end

  def north_headers(extra = {})
    {
      'Content-Type' => 'application/json',
      'ETag' => '"north-v1"',
      'Cache-Control' => 'max-age=300',
      'X-Report-Region' => 'north',
      'X-Report-Total' => '8',
      'X-Report-Id' => 'north-8',
      'X-Report-Batch' => '2026-12-11'
    }.merge(extra)
  end

  describe 'two south entry-points sharing one detail' do
    before do
      transport.on(south_url) do
        raw_response(body: json_rows(5, 'south'), headers: south_headers)
      end
    end

    it 'confirms both entry-points from a single fetched body' do
      first = report.confirm_south(south_url, entry: :desk, batch: '2026-12-11')
      second = report.confirm_south(south_url, entry: :archive, batch: '2026-12-11')

      expect(first).to be_ok
      expect(second).to be_ok
      expect(first.row_count).to eq(5)
      expect(second.row_count).to eq(5)
      expect(transport.count(south_url)).to eq(1)
    end

    it 'keeps a receipt for each declared source' do
      report.confirm_south(south_url, entry: :desk, batch: '2026-12-11')
      report.confirm_south(south_url, entry: :archive, batch: '2026-12-11')

      document = report.document
      expect(document.south_receipts.map(&:source_id)).to contain_exactly(:desk, :archive)
      expect(document.receipt_for(:south, source_id: :desk)).to be_ok
      expect(document.receipt_for(:south, source_id: :archive)).to be_ok
    end

    it 'does not fetch the confirmed body again on replay' do
      report.confirm_south(south_url, entry: :desk, batch: '2026-12-11')
      report.confirm_south(south_url, entry: :desk, batch: '2026-12-11', replay: true)

      expect(transport.count(south_url)).to eq(1)
    end
  end

  describe 'the north half arriving later' do
    before do
      transport.on(south_url) do
        raw_response(body: json_rows(5, 'south'), headers: south_headers)
      end

      visits = 0
      transport.on(north_url) do
        visits += 1
        case visits
        when 1
          # The first north request is answered with the legacy whole-region body.
          raw_response(
            body: json_rows(12, 'whole'),
            headers: {
              'Content-Type' => 'application/json',
              'X-Report-Region' => 'legacy',
              'X-Report-Total' => '12'
            }
          )
        when 2
          raw_response(body: json_rows(3, 'north', 5), headers: north_headers('X-Report-Total' => '8'))
        when 3
          raw_response(body: json_rows(8, 'north', 5), headers: north_headers)
        else
          raw_response(code: 304, headers: { 'ETag' => '"north-v1"', 'Cache-Control' => 'max-age=300' })
        end
      end

      transport.on(legacy_url) do
        raw_response(
          body: json_rows(12, 'whole'),
          headers: {
            'Content-Type' => 'application/json',
            'X-Report-Region' => 'legacy',
            'X-Report-Total' => '12'
          }
        )
      end
    end

    it 'confirms the south and leaves the north pending' do
      report.confirm_south(south_url, entry: :desk, batch: '2026-12-11')
      north = report.confirm_north(north_url, batch: '2026-12-11')

      expect(north).to be_pending_north
      expect(north).not_to be_confirmed
      expect(report.document.pending_regions).to eq([:north])
      expect(report.document).to be_incomplete
    end

    it 'keeps the legacy whole-region report readable while the north is pending' do
      report.confirm_south(south_url, entry: :desk, batch: '2026-12-11')
      report.confirm_north(north_url, batch: '2026-12-11')
      legacy = report.confirm_legacy(legacy_url, batch: '2026-12-11')

      expect(legacy).to be_ok
      expect(legacy.row_count).to eq(12)
      expect(report).to be_legacy_available
      expect(report.document.total).to eq(5)
    end

    it 'reports a partial north without treating it as final' do
      report.confirm_south(south_url, entry: :desk, batch: '2026-12-11')
      report.confirm_north(north_url, batch: '2026-12-11')
      partial = report.confirm_north(north_url, batch: '2026-12-11')

      expect(partial).to be_pending_north
      expect(partial.received_count).to eq(3)
      expect(partial.expected_count).to eq(8)
    end

    it 'reaches 13 rows once the north is complete' do
      report.confirm_south(south_url, entry: :desk, batch: '2026-12-11')
      report.confirm_south(south_url, entry: :archive, batch: '2026-12-11')
      report.confirm_north(north_url, batch: '2026-12-11')
      report.confirm_north(north_url, batch: '2026-12-11')
      final = report.confirm_north(north_url, batch: '2026-12-11')

      document = report.document
      expect(final).to be_ok
      expect(document.total).to eq(13)
      expect(document).to be_complete
      expect(document.pending_regions).to be_empty
    end

    it 'does not erase the evidence that the north was pending' do
      report.confirm_south(south_url, entry: :desk, batch: '2026-12-11')
      report.confirm_north(north_url, batch: '2026-12-11')
      report.confirm_north(north_url, batch: '2026-12-11')
      report.confirm_north(north_url, batch: '2026-12-11')

      document = report.document
      expect(document).to be_complete
      expect(document.was_pending?(:north)).to be(true)
      expect(document.was_pending?(:south)).to be(false)
      expect(document.pending_history.map { |event| event[:region] }).to include(:north)
    end

    it 'reuses the stored body on a later 304' do
      report.confirm_south(south_url, entry: :desk, batch: '2026-12-11')
      report.confirm_north(north_url, batch: '2026-12-11')
      report.confirm_north(north_url, batch: '2026-12-11')
      report.confirm_north(north_url, batch: '2026-12-11')

      clock_state[:at] += 400
      revalidated = report.confirm_north(north_url, batch: '2026-12-11')

      expect(revalidated).to be_revalidated
      expect(revalidated.row_count).to eq(8)
      expect(revalidated.body_bytes.positive?).to be(true)
      expect(transport.count(north_url)).to eq(4)
    end
  end

  describe 'entry-points that share an address' do
    let(:shared_url) { 'https://reports.example.com/daily/shared' }

    before do
      transport.on(shared_url) do |request|
        if request.headers['X-Want'] == 'north'
          raw_response(
            body: json_rows(5, 'south'),
            headers: south_headers('X-Report-Id' => 'shared-south')
          )
        else
          raw_response(body: json_rows(5, 'south'), headers: south_headers)
        end
      end
    end

    it 'does not let the south answer settle the north declaration' do
      south = report.confirm_south(shared_url, batch: '2026-12-11', headers: { 'X-Want' => 'south' })
      north = report.confirm_north(shared_url, batch: '2026-12-11', headers: { 'X-Want' => 'north' })

      expect(south).to be_confirmed
      expect(north).not_to be_confirmed
      expect(north).to be_stale
      expect(report.document).to be_incomplete
      expect(report.document.pending_regions).to eq([:north])
    end

    it 'does not answer a different batch from the first batch cache' do
      report.confirm_south(shared_url, entry: :first, batch: 'one', headers: { 'X-Want' => 'south' })
      other = report.confirm_south(shared_url, entry: :second, batch: 'two', headers: { 'X-Want' => 'south' })

      expect(other).to be_ok
      expect(transport.count(shared_url)).to eq(2)
    end
  end

  describe 'freshness' do
    let(:cache_control_url) { 'https://reports.example.com/daily/fresh' }

    before do
      transport.on(cache_control_url) do
        raw_response(
          body: json_rows(5, 'south'),
          headers: south_headers('Cache-Control' => 'max-age=60')
        )
      end
    end

    it 'reuses a fresh stored response without a second request' do
      first = report.confirm_south(cache_control_url, batch: '2026-12-11')
      second = report.confirm_south(cache_control_url, batch: '2026-12-11')

      expect(first).to be_ok
      expect(second).to be_from_cache
      expect(transport.count(cache_control_url)).to eq(1)
    end
  end

  describe 'cache control parsing' do
    it 'parses directives case-insensitively and exposes max-age' do
      directives = HTTParty::DailyReport::CacheControl.directives('Max-Age=30, No-Store')
      expect(directives[:'max-age']).to eq('30')
      expect(directives[:'no-store']).to be(true)
      expect(HTTParty::DailyReport::CacheControl.max_age('max-age=30')).to eq(30)
    end

    it 'ignores a no-store response' do
      store = HTTParty::DailyReport::Store.new
      raw = raw_response(headers: { 'Cache-Control' => 'no-store', 'ETag' => '"x"' })
      expect(store.put(base_key: 'k', response: raw, request_headers: {}, scope: {})).to be_nil
    end
  end

  describe 'receipts' do
    before do
      transport.on(south_url) do
        raw_response(body: json_rows(5, 'south'), headers: south_headers)
      end
    end

    it 'is immutable and hash-accessible' do
      receipt = report.confirm_south(south_url, batch: '2026-12-11')

      expect(receipt[:status]).to eq(:ok)
      expect(receipt[:rows].size).to eq(5)
      expect(receipt).to be_frozen
      expect { receipt.rows << {} }.to raise_error(FrozenError)
    end

    it 'keeps the declared scope on the receipt' do
      receipt = report.confirm_south(south_url, batch: '2026-12-11')
      expect(receipt.batch).to eq('2026-12-11')
      expect(receipt.region).to eq(:south)
    end

    it 'applies only confirmations that match the declaration' do
      confirmed = report.confirm_south(south_url, batch: '2026-12-11')
      stale = HTTParty::DailyReport::Receipt.new(region: :north, status: :stale)
      echoed = HTTParty::DailyReport::Receipt.new(region: :north, status: :pending_north)

      expect(confirmed).to be_effective
      expect(stale).not_to be_effective
      expect(echoed).not_to be_effective
    end

    it 'separates the south rows from the north rows' do
      report.confirm_south(south_url, batch: '2026-12-11')

      expect(report.south_rows.size).to eq(5)
      expect(report.north_rows).to be_empty
    end
  end
end
