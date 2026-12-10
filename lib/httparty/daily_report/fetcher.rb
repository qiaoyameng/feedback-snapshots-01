# frozen_string_literal: true

require 'json'
require 'time'

require 'httparty/daily_report/cache'
require 'httparty/daily_report/ledger'

module HTTParty
  class DailyReport
    # What one entry-point says it is asking for. A declaration is part of the
    # cache identity: two entry-points that share a URL but declare different
    # regions (or batches) are never allowed to settle each other's work.
    class Declaration
      REGIONS = %i[south north legacy].freeze

      attr_reader :region, :batch, :date, :entry, :options

      def initialize(region: nil, batch: nil, date: nil, entry: nil, options: {})
        @region = region.nil? ? nil : region.to_sym
        @batch = batch
        @date = normalize_date(date)
        @entry = entry
        @options = options
      end

      def complete?
        !region.nil?
      end

      def south?
        region == :south
      end

      def north?
        region == :north
      end

      def legacy?
        region == :legacy
      end

      # The identity of the declared scope: region, batch/date. It deliberately
      # does NOT include the entry-point name, because two entry-points that
      # declare the same region and batch share one real detail.
      def scope
        {
          region: region,
          batch: batch.nil? ? date : batch,
          date: date
        }
      end

      def to_h
        { region: region, batch: batch, date: date, entry: entry }
      end

      def body_field
        return nil if region.nil?
        region == :legacy ? :whole : region
      end

      private

      def normalize_date(date)
        return nil if date.nil?
        return date if date.respond_to?(:iso8601) && !date.is_a?(String)
        date.to_s
      end
    end

    # Fetches one declared region and turns the response into a Receipt.
    #
    # The pipeline is: look up a stored response for the declared scope ->
    # reuse it when it is fresh -> otherwise send a conditional GET with the
    # stored validator and record 200/304/other. A replay of an already
    # confirmed source is answered from the stored body without asking for it
    # again.
    class Fetcher
      attr_reader :store, :request_headers, :clock, :transport

      def initialize(store: nil, request_headers: nil, clock: nil, transport: nil)
        @store = store || Store.new
        @request_headers = request_headers || {}
        @clock = clock || -> { Time.now }
        @transport = transport || method(:default_transport)
      end

      def call(url:, declaration:, options: {}, now: nil)
        now ||= clock.call
        scope = declaration.scope
        base_key = base_key(url, declaration, scope)
        entry = store.find(base_key: base_key, request_headers: request_headers, scope: scope, now: now)
        conditional = conditional_headers(entry)

        if entry && entry.fresh?(now)
          receipt = receipt_from_entry(
            entry,
            declaration: declaration,
            source: :cache,
            now: now,
            reason: :fresh
          )
          # A fresh *incomplete* north body is still only a partial delivery: it
          # must be revalidated, never reused as the final report.
          return receipt unless declaration.north? && receipt.pending_north?

          conditional = conditional_headers(entry)
        end

        if options[:replay] && entry
          return receipt_from_entry(
            entry,
            declaration: declaration,
            source: :replay,
            now: now,
            reason: :replay
          )
        end

        response = perform(url, options, conditional)
        classify(response, url: url, declaration: declaration, entry: entry, now: now,
                         conditional: conditional)
      end

      private

      def base_key(url, declaration, scope)
        [url.to_s, scope.sort_by { |key, _value| key.to_s }.map { |key, value| "#{key}=#{value}" }.join('&')].join(' ')
      end

      # A fresh stored response never requires its body to be fetched again,
      # regardless of which entry-point asks for it.
      def conditional_headers(entry)
        return {} if entry.nil?
        headers = {}
        headers['If-None-Match'] = entry.etag if entry.etag
        headers['If-Modified-Since'] = entry.last_modified if entry.last_modified && !entry.etag
        headers
      end

      def perform(url, options, conditional)
        headers = request_headers.merge(options[:headers] || {}).merge(conditional)
        transport.call(url, options.merge(headers: headers))
      end

      def default_transport(url, options)
        HTTParty.get(url, options)
      end

      def classify(response, url:, declaration:, entry:, now:, conditional:)
        code = response.code.to_i
        metadata = extract_metadata(response)
        if code == 200
          # A 200 whose declaration disagrees with what it claims to be is not
          # silently accepted: that is how one entry-point would otherwise
          # settle the other's work.
          declared = declared_region(response)
          if declared && declaration.region && declared != declaration.region
            rows = extract_rows(response)
            if legacy_region?(declared) && declaration.north?
              # The north request was answered with the legacy whole-region
              # report. That is still evidence that the north is outstanding,
              # not a north confirmation.
              return build_receipt(
                declaration,
                status: :pending_north,
                rows: [],
                detail: {
                  status: :pending_north,
                  expected: north_expected(response),
                  received: 0,
                  missing: north_expected(response),
                  percentage: 0.0,
                  legacy_echo: true,
                  legacy_rows: rows
                },
                metadata: metadata.merge(expected_region: declared),
                source: nil,
                url: url,
                code: code,
                body: response_body(response),
                headers: response_headers(response),
                now: now
              )
            end

            if legacy_region?(declared) && declaration.legacy?
              # Fetching the legacy endpoint explicitly keeps the whole-region
              # body readable for use while the halves fill in.
              return build_receipt(
                declaration,
                status: :legacy,
                rows: rows,
                detail: {
                  status: :ok,
                  expected: rows.size,
                  received: rows.size,
                  missing: 0,
                  percentage: 100.0,
                  legacy: true
                },
                metadata: metadata.merge(expected_region: declared),
                source: nil,
                url: url,
                code: code,
                body: response_body(response),
                headers: response_headers(response),
                now: now
              )
            end

            return build_receipt(
              declaration,
              status: :stale,
              rows: [],
              metadata: metadata.merge(expected_region: declared),
              source: nil,
              url: url,
              code: code,
              body: response_body(response),
              headers: response_headers(response),
              now: now
            )
          end

          rows = extract_rows(response)
          # A north request that is answered with the legacy whole-region
          # payload has not received the real north report, even though the
          # response is a valid 200. It must stay outstanding.
          if declaration.north? && echoed_legacy_body?(response, rows)
            return build_receipt(
              declaration,
              status: :pending_north,
              rows: [],
              detail: {
                status: :pending_north,
                expected: north_expected(response),
                received: 0,
                missing: north_expected(response),
                percentage: 0.0,
                legacy_echo: true
              },
              metadata: metadata.merge(reason: :legacy_echo),
              source: nil,
              url: url,
              code: code,
              body: response_body(response),
              headers: response_headers(response),
              now: now
            )
          end

          detail = classify_rows(rows, response, declaration)

          # A batch's expected total that is still the whole-region total means
          # the endpoint answered with the whole region, not the declared part.
          # Leaving that out of the count is what keeps the other entry-point's
          # cached answer from being reported as this batch's completion.
          batch_expected = declared_batch_expected(response)
          if declaration.batch && batch_expected && batch_expected >= detail[:expected] &&
             whole_region_total?(response, batch_expected)
            detail = detail.merge(
              status: :pending_north,
              expected: batch_expected,
              partial: true,
              expected_region: declared_region(response)
            )
          end

          store.put(
            base_key: base_key(url, declaration, declaration.scope),
            response: response,
            request_headers: request_headers,
            scope: declaration.scope,
            url: url,
            now: now
          )
          return build_receipt(
            declaration,
            status: detail[:status],
            rows: rows,
            detail: detail,
            metadata: metadata,
            source: nil,
            url: url,
            code: code,
            body: response_body(response),
            headers: response_headers(response),
            now: now
          )
        end

        if code == 304
          if entry.nil?
            return build_receipt(
              declaration,
              status: :not_modified,
              rows: [],
              metadata: metadata,
              source: nil,
              url: url,
              code: code,
              body: response_body(response),
              headers: response_headers(response),
              now: now,
              error: '304 without a stored response'
            )
          end
          entry.refresh!(response_headers(response), now: now)
          return receipt_from_entry(
            entry,
            declaration: declaration,
            source: :revalidated,
            now: now,
            reason: :not_modified
          )
        end

        build_receipt(
          declaration,
          status: code.to_i >= 400 ? :error : :parse_error,
          rows: [],
          metadata: metadata,
          source: nil,
          url: url,
          code: code,
          body: response_body(response),
          headers: response_headers(response),
          now: now
        )
      end

      def receipt_from_entry(entry, declaration:, source:, now:, reason:)
        stored = entry.response
        rows = extract_rows(stored)
        detail = classify_rows(rows, stored, declaration)
        detail = detail.merge(reason: reason, freshness: entry.age(now))
        build_receipt(
          declaration,
          status: detail[:status],
          rows: rows,
          detail: detail,
          metadata: extract_metadata(stored).merge(revalidated_at: now),
          source: source,
          source_id: entry.source_id,
          url: entry.url,
          code: stored.code,
          body: response_body(stored),
          headers: response_headers(stored),
          now: now
        )
      end

      def extract_metadata(response)
        {
          etag: response_headers(response)['etag'],
          last_modified: response_headers(response)['last-modified'],
          id: response_headers(response)['x-report-id'] || response_headers(response)['x-report-batch'],
          cache_control: response_headers(response)['cache-control']
        }
      end

      # Accept both HTTParty::Response and a bare Net::HTTPResponse.
      def response_headers(response)
        Headers.for(response)
      end

      def response_body(response)
        response.is_a?(HTTParty::Response) ? response.body : response.body
      end

      def declared_region(response)
        value = response_headers(response)['x-report-region']
        value.nil? ? nil : value.to_s.downcase.to_sym
      end

      def declared_batch_expected(response)
        value = response_headers(response)['x-report-batch-total'].to_i
        value.positive? ? value : nil
      end

      # The expected total for a batch. A response whose batch count still
      # equals the whole-region count is reporting the whole region, not the
      # declared part, so it cannot settle that batch.
      def whole_region_total?(response, batch_expected)
        whole = response_headers(response)['x-report-whole-total'].to_i
        whole.positive? && whole == batch_expected
      end

      def extract_rows(response)
        if defined?(HTTParty::Response) && response.is_a?(HTTParty::Response)
          parsed = response.parsed_response
        else
          parsed = parse_raw_response(response)
        end
        rows = case parsed
               when Array then parsed
               when Hash
                 value = parsed['rows'] || parsed[:rows] || parsed['reports'] || parsed[:reports]
                 value.is_a?(Array) ? value : [parsed]
               else
                 []
               end
        rows.filter_map { |row| normalize_row(row) }
      end

      def parse_raw_response(response)
        body = response_body(response).to_s
        return body if body.empty?

        content_type = response_headers(response)['content-type'].to_s
        if content_type.include?('json')
          JSON.parse(body)
        else
          body
        end
      rescue JSON::ParserError
        body
      end

      def normalize_row(row)
        return nil if row.nil?
        row.respond_to?(:to_h) ? row.to_h : row
      end

      def legacy_region?(region)
        region == :legacy || region == :whole
      end

      # A north response that carries the whole-region payload is the legacy
      # report being echoed, not the real northern half.
      def echoed_legacy_body?(response, rows)
        return true if legacy_region?(declared_region(response))

        total = (response_headers(response)['x-report-total'] || response_headers(response)['x-total-count']).to_i
        whole = (response_headers(response)['x-report-whole-total'] || 0).to_i
        total.positive? && whole.positive? && rows.size >= whole
      end

      def expected_count(response, rows)
        value = (response_headers(response)['x-report-total'] || response_headers(response)['x-total-count']).to_i
        value.positive? ? value : rows.size
      end

      # The north count when the response is the legacy whole-region echo.
      # Prefer the batch's northern total; fall back to the whole total so the
      # receipt still shows that the north is outstanding.
      def north_expected(response)
        headers = response_headers(response)
        value = (headers['x-report-north-total'] || headers['x-report-part-total'] ||
                 headers['x-report-total'] || headers['x-total-count']).to_i
        value.positive? ? value : 0
      end

      def classify_rows(rows, response, declaration)
        expected = (response_headers(response)['x-report-total'] || response_headers(response)['x-total-count']).to_i
        expected = rows.size if expected <= 0
        received = rows.size
        missing = expected - received
        percentage = expected.positive? ? (received * 100.0 / expected).round(1) : 100.0

        status =
          if received.zero?
            :empty
          elsif declaration.north? && missing.positive?
            :pending_north
          elsif missing.positive?
            :pending
          else
            :ok
          end

        {
          status: status,
          key: response_headers(response)['x-report-id'],
          expected: expected,
          received: received,
          missing: missing,
          percentage: percentage,
          returned: response_headers(response)['x-returned-count']&.to_i,
          missing_rows: missing.positive? ? missing_identifiers(rows, expected) : []
        }
      end

      def missing_identifiers(rows, expected)
        ids = rows.map { |row| row[:id] || row['id'] || row[:number] || row['number'] }.compact
        (1..expected).to_a.reject { |index| ids.include?(index) || ids.include?(index.to_s) }
      end

      def build_receipt(declaration, status:, rows:, detail: nil, metadata: {}, source: nil,
                        source_id: nil, url: nil, code: nil, body: nil, headers: nil,
                        now: nil, error: nil)
        errors = error ? [error] : []
        Receipt.new(
          region: declaration.region,
          batch: declaration.batch,
          status: status,
          detail: detail,
          rows: rows,
          errors: errors,
          metadata: metadata,
          source: source,
          # Every entry-point keeps its own receipt even when it shares the
          # detail with another one; the declared entry name identifies it.
          source_id: source_id || declaration.entry || declaration.region,
          request_url: url,
          request_headers: request_headers,
          requested_at: now,
          code: code,
          body: body,
          headers: headers
        )
      end
    end
  end
end
