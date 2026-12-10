# frozen_string_literal: true

$LOAD_PATH.unshift File.expand_path('../lib', __dir__)

require 'minitest/autorun'
require 'httparty'
require 'httparty/reporting'

module ReportingTestSupport
  Response = HTTParty::Reporting::FetchResponse

  def catalog(entries, release: nil, summary_release: nil)
    HTTParty::Reporting::Catalog.new(
      entries: entries,
      release: release,
      summary_release: summary_release
    )
  end

  def evidence(region:, release:, url:, body:, etag: nil, rows: nil)
    validator = etag ? { 'etag' => etag } : {}
    HTTParty::Reporting::Evidence.new(
      region: region,
      release: release,
      url: url,
      body: body,
      validator: validator,
      row_count: rows
    )
  end

  def marker(store, region:, release:, url:, etag:)
    store.record_marker(
      region: region,
      release: release,
      url: url,
      validator: { 'etag' => etag },
      source_digest: "marker-#{region}"
    )
  end

  def fetcher(responses)
    queue = responses.dup
    lambda do |url, headers, regions|
      response = queue.shift
      raise "unexpected request for #{url}" if response.nil?

      case response
      when Symbol
        raise "no response queued for #{url}" unless queue.first.respond_to?(:call)

        response = queue.first.call(url, headers, regions)
      end

      if response.respond_to?(:call)
        response.call(url, headers, regions)
      else
        response
      end
    end
  end

  # Routes a response to the first queued handler whose URL matches.
  def by_url(routes)
    lambda do |url, headers, _regions|
      response = routes[url]
      raise "unexpected request for #{url}" if response.nil?

      response.respond_to?(:call) ? response.call(url, headers) : response
    end
  end

  def csv(rows, header = %w[id amount])
    table = [header] + rows.map { |row| row.map(&:to_s) }
    table.map { |row| row.join(',') }.join("\n") + "\n"
  end
end
