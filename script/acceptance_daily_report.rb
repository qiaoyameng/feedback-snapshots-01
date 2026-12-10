# frozen_string_literal: true

# Offline acceptance checks for the daily report ingestion work.
#
# This environment has no RSpec and no network access, so these checks use a
# small canned-response harness instead of WebMock and loopback servers. Run:
#
#   ruby -Ilib script/acceptance_daily_report.rb
#
# Exits non-zero on the first failed expectation.

require 'httparty'
require_relative 'offline_harness'

module AcceptanceDailyReport
  include HTTParty::OfflineHarness

  module_function

  CHECKS = []

  class Failure < StandardError; end

  def check(name)
    CHECKS << name
    yield
    puts "ok   #{name}"
  rescue Failure, StandardError => e
    puts "FAIL #{name}: #{e.class}: #{e.message}"
    raise
  end

  def assert_equal(expected, actual, label = nil)
    return if expected == actual

    raise Failure, "#{label || 'expected'} #{expected.inspect} != #{actual.inspect}"
  end

  def assert(condition, message)
    raise Failure, message unless condition
  end

  def adapter_for(responses)
    connection = Connection.new(responses)
    Class.new(HTTParty::ConnectionAdapter) do
      define_method(:connection) { connection }
    end
  end

  def perform(path, responses, options = {}, &block)
    connection = Connection.new(responses)
    adapter = Class.new(HTTParty::ConnectionAdapter) do
      define_method(:connection) { connection }
    end
    HTTParty::Request.new(Net::HTTP::Get, "http://example.com#{path}", options.merge(connection_adapter: adapter)).perform(&block)
  end

  def csv_response(body, uri, content_type: 'text/csv; charset=utf-8', code: 200, location: nil)
    Response.new(code: code, body: body, content_type: content_type, location: location, uri: URI(uri))
  end

  REPORT = "store,qty,note\r\n\"A\",3,\"ok\"\r\n\"B\",4,\"x,y\r\nz\"\r\n"

  def run
    check 'download entry: final rows, address and media type' do
      response = perform('/start.csv', [
        csv_response('store,qty,note\r\nZ,9,redirect-body\r\n', 'http://example.com/start.csv', code: 302, location: '/final.csv'),
        csv_response(REPORT, 'http://example.com/final.csv')
      ], format: :csv)

      assert_equal 200, response.code
      assert_equal 'http://example.com/final.csv', response.uri.to_s
      assert_equal 'text/csv', response.media_type
      assert_equal [%w[store qty note], %w[A 3 ok], ['B', '4', "x,y\r\nz"]], response.parsed_response
    end

    check 'fragment entry: same rows, address and media type' do
      report = HTTParty::DailyReport.new
      fragments = []
      perform('/start.csv', [
        csv_response('store,qty,note\r\nZ,9,redirect-body\r\n', 'http://example.com/start.csv', code: 302, location: '/final.csv'),
        csv_response(REPORT, 'http://example.com/final.csv')
      ]) do |fragment|
        fragments << [fragment.code, fragment.uri.to_s, fragment.media_type]
        report << fragment
      end

      assert_equal [[302, 'http://example.com/start.csv', nil], [200, 'http://example.com/final.csv', 'text/csv']], fragments
      outcome = report.finish
      assert_equal :published, outcome.state
      assert_equal 'http://example.com/final.csv', report.uri.to_s
      assert_equal 'text/csv', report.media_type
      expected = [
        {store: 'A', qty: 3, note: 'ok'},
        {store: 'B', qty: 4, note: "x,y\r\nz"}
      ]
      assert_equal expected, report.rows.map(&:to_h)
    end

    check 'download and fragment entries agree on data rows' do
      downloaded = HTTParty::DailyReport.from_response(
        perform('/final.csv', [csv_response(REPORT, 'http://example.com/final.csv')], format: :csv)
      )
      streamed = HTTParty::DailyReport.new
      perform('/final.csv', [csv_response(REPORT, 'http://example.com/final.csv')]) do |fragment|
        streamed << fragment
      end
      streamed.finish

      assert_equal downloaded.rows.map(&:to_h), streamed.rows.map(&:to_h)
      assert_equal downloaded.uri.to_s, streamed.uri.to_s
      assert_equal downloaded.media_type, streamed.media_type
    end

    check 'prefix only: waiting is distinct from published' do
      report = HTTParty::DailyReport.new
      outcome = report.feed("store,qty,note\r\n\"A\",3,\"done\"\r\n\"B\",4,\"incompl")
      assert_equal :waiting, outcome.state
      assert_equal [{store: 'A', qty: 3, note: 'done'}], outcome.preview.map(&:to_h)
      assert report.rows.empty?, 'rows must not publish while waiting'
      assert_equal :waiting, report.feed("compl\"\r\n").state
      assert report.rows.empty?, 'a closed record alone is still not published'
      assert_equal :published, report.finish.state
      assert_equal 2, report.count
    end

    check 'valid header-only report publishes zero rows' do
      report = HTTParty::DailyReport.from_response(
        csv_response("store,qty,note\r\n", 'http://example.com/empty.csv')
      )
      assert_equal :published, report.state
      assert_equal 0, report.count
    end

    check 'incomplete header reports the header it received' do
      report = HTTParty::DailyReport.from_response(
        csv_response("store,qty\r\nA,3\r\n", 'http://example.com/short.csv')
      )
      assert_equal :quarantined, report.state
      assert_equal %w[store qty], report.header
      assert report.reason.include?('store,qty'), report.reason
    end

    check 'HTML 200 notification is only pending' do
      report = HTTParty::DailyReport.from_response(
        perform('/notice', [Response.new(code: 200, body: '<h1>report later</h1>', content_type: 'text/html', uri: URI('http://example.com/notice'))])
      )
      assert_equal :pending, report.state
      assert_equal 0, report.count
      assert_equal ['HTML notification'], report.pending.map(&:reason)
    end

    check 'retry replaces the last pending result only' do
      report = HTTParty::DailyReport.new
      report.hold('HTML notification')
      report.retry_with(csv_response(REPORT, 'http://example.com/final.csv'))
      assert_equal :published, report.state
      assert report.pending.empty?, 'pending should be replaced'
      assert_equal 2, report.count
    end

    check 'redirect body rows are not counted' do
      report = HTTParty::DailyReport.new
      report << HTTParty::ResponseFragment.new(
        "store,qty,note\r\nZ,9,redirect-body\r\n",
        csv_response('', 'http://example.com/start.csv', code: 302).build,
        nil
      )
      perform('/final.csv', [csv_response(REPORT, 'http://example.com/final.csv')]) { |fragment| report << fragment }
      report.finish
      assert_equal [{store: 'A', qty: 3, note: 'ok'}, {store: 'B', qty: 4, note: "x,y\r\nz"}], report.rows.map(&:to_h)
    end

    check 'truncated tail: preview rows visible, ledger withheld' do
      report = HTTParty::DailyReport.new
      report.feed("store,qty,note\r\n\"A\",3,\"seen\"\r\n\"B\",4,\"half")
      assert_equal [{store: 'A', qty: 3, note: 'seen'}], report.preview_rows.map(&:to_h)
      assert report.rows.empty?, 'formal account must wait for the tail'

      report.feed("done\"\r\n")
      assert report.rows.empty?, 'closed byte stream alone must not publish'
      outcome = report.finish
      assert_equal :published, outcome.state
      assert_equal 2, report.count
    end

    check 'trailing quote mismatch quarantines whole item but keeps previews' do
      report = HTTParty::DailyReport.new
      report.feed("store,qty,note\r\n\"A\",3,\"seen\"\r\n")
      report.feed("\"B\",4,\"broken\r\n")
      outcome = report.finish
      assert_equal :quarantined, outcome.state
      assert report.rows.empty?, 'quarantined item must not post a ledger'
      assert_equal [{store: 'A', qty: 3, note: 'seen'}], report.preview_rows.map(&:to_h)
      assert_equal 'http://example.com/final.csv', report.preview_rows.first.origin.to_s if report.preview_rows.first.origin
    end

    check 'staged bytes track the open record, not the row count' do
      one = HTTParty::DailyReport.new
      many = HTTParty::DailyReport.new
      one.feed("store,qty,note\r\n")
      many.feed("store,qty,note\r\n")
      1.times { one.feed("s,2,n\r\n") }
      400.times { many.feed("s,2,n\r\n") }
      assert_equal 0, one.staged_bytes
      assert_equal 0, many.staged_bytes

      one.feed('s,2,"open')
      many.feed('s,2,"open')
      assert_equal one.staged_bytes, many.staged_bytes
      assert_equal 9, one.staged_bytes
    end

    check 'abort then full resend: preview address kept, ledger not doubled' do
      report = HTTParty::DailyReport.new(origin: 'http://example.com/old')
      report.feed("store,qty,note\r\n\"A\",3,\"one\"\r\n\"B\",4,\"tw")
      assert_equal [{store: 'A', qty: 3, note: 'one'}], report.preview_rows.map(&:to_h)
      first = report.preview_rows.first
      assert_equal 'http://example.com/old', first.origin.to_s
      report.abort!

      report.feed("store,qty,note\r\n\"A\",3,\"one\"\r\n\"B\",4,\"two\"\r\n", origin: 'http://example.com/old')
      report.finish

      assert_equal :published, report.state
      assert_equal [{store: 'A', qty: 3, note: 'one'}, {store: 'B', qty: 4, note: 'two'}], report.rows.map(&:to_h)
      assert_equal 'http://example.com/old', report.rows.first.origin.to_s
      assert_equal 2, report.count
    end

    puts "\n#{CHECKS.size} checks passed"
  end
end

AcceptanceDailyReport.run
