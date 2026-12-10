# frozen_string_literal: true

require 'time'

module HTTParty
  # Private conditional-cache used by HTTParty::DailyReport (and usable on its
  # own). It stores the concrete response a resource was last delivered with,
  # keyed by the resource, the request headers named by Vary, and the caller's
  # own scope (region/batch/date declarations), so one entry-point's declaration
  # can never settle another entry-point's work.
  #
  # The unit of reuse is the *stored response*, not an answer derived from it.
  # A cache hit therefore hands back the same body that was originally
  # confirmed; a revalidation that comes back 304 refreshes the stored metadata
  # without asking for the body again.
  class DailyReport
    module CacheControl
      module_function

      # Returns the directives of a Cache-Control header as a hash with
      # downcased, symbolised names and numeric values for max-age/s-maxage.
      def directives(value)
        return {} if value.nil?
        value.to_s.split(',').each_with_object({}) do |part, result|
          name, argument = part.strip.split('=', 2)
          next if name.nil? || name.empty?
          key = name.downcase.to_sym
          result[key] = argument.nil? ? true : argument.strip.delete('"').strip
        end
      end

      def no_store?(value)
        directives(value).key?(:'no-store')
      end

      def max_age(value)
        parsed = directives(value)
        raw = parsed[:'s-maxage'] || parsed[:'max-age']
        raw.is_a?(String) && raw.match?(/\A\d+\z/) ? raw.to_i : nil
      end
    end

    # Header access shared by the cache and the fetcher. A raw
    # Net::HTTPResponse is itself a Net::HTTPHeader; an HTTParty::Response
    # exposes #headers.
    module Headers
      module_function

      def for(response)
        if defined?(HTTParty::Response) && response.is_a?(HTTParty::Response)
          response.headers
        else
          response
        end
      end
    end

    # A stored 200 response together with everything needed to decide whether
    # it may still be reused and which request headers vary its representation.
    class Entry
      attr_reader :base_key, :key, :response, :scope, :vary_fields, :received_at,
                  :max_age, :stored_at, :source_id, :url

      def initialize(base_key:, key:, response:, scope:, vary_fields:, received_at:,
                     max_age:, source_id: nil, url: nil)
        @base_key = base_key
        @key = key
        @response = response
        @scope = scope
        @vary_fields = vary_fields
        @received_at = received_at
        @max_age = max_age
        @source_id = source_id
        @stored_at = received_at
        @url = url
      end

      def fresh?(now = Time.now)
        return false if @max_age.nil? || @max_age <= 0
        @received_at + @max_age > now
      end

      def age(now = Time.now)
        [now - @received_at, 0].max
      end

      def etag
        response_headers['etag']
      end

      def last_modified
        response_headers['last-modified']
      end

      def body
        @response.body
      end

      # A raw Net::HTTPResponse is itself a header container; an
      # HTTParty::Response exposes #headers.
      def response_headers
        Headers.for(@response)
      end

      # A 304 is allowed to carry replacement metadata for the stored response.
      def refresh!(fresh_headers, now: Time.now)
        merge_headers(fresh_headers)
        @received_at = now
        @max_age = SelfMetadata.max_age_for(response_headers, now)
        self
      end

      def merge_headers(new_headers)
        return if new_headers.nil?
        %w[etag last-modified cache-control expires date age vary].each do |name|
          value = new_headers[name]
          next if value.nil?
          response_headers[name] = value
        end
      end

      def to_h
        {
          key: key,
          base_key: base_key,
          scope: scope,
          vary_fields: vary_fields,
          received_at: received_at,
          max_age: max_age,
          etag: etag,
          last_modified: last_modified,
          code: response.code,
          body_bytes: response.body.to_s.bytesize
        }
      end

      def inspect
        "#<#{self.class} key=#{key.inspect} max_age=#{max_age.inspect} etag=#{etag.inspect}>"
      end
    end

    module SelfMetadata
      module_function

      # Freshness lifetime in seconds. Explicit max-age/s-maxage wins; otherwise
      # a valid Expires/Date pair is used; otherwise the response is considered
      # only usable for revalidation, never for a blind cache hit.
      def max_age_for(headers, now = Time.now)
        cache_control = headers['cache-control']
        explicit = CacheControl.max_age(cache_control)
        return explicit if explicit
        return nil if CacheControl.directives(cache_control).key?(:'no-store')

        expires = headers['expires']
        date = headers['date']
        return nil if expires.nil? || date.nil?

        expires_at = Time.httpdate(expires)
        received_at = Time.httpdate(date)
        (expires_at - received_at).to_i
      rescue ArgumentError
        nil
      end

      def received_at_for(headers, now = Time.now)
        age = headers['age'].to_i
        age.positive? ? now - age : now
      end
    end

    # Bounded in-process store. One store can be shared by several entry-points;
    # that is what makes two clients that declare the same region and batch see
    # the same confirmed report.
    class Store
      DEFAULT_MAX_ENTRIES = 64

      def initialize(max_entries: DEFAULT_MAX_ENTRIES)
        @max_entries = max_entries
        @entries = {}
        @by_base = Hash.new { |hash, base| hash[base] = [] }
        @mutex = Mutex.new
      end

      def size
        @mutex.synchronize { @entries.size }
      end

      def keys
        @mutex.synchronize { @entries.keys }
      end

      # Finds a usable stored representation for the same resource, request
      # headers and caller scope. Returns nil when there is none.
      def find(base_key:, request_headers:, scope:, now: Time.now)
        @mutex.synchronize do
          candidate_entries(base_key).reverse_each do |entry|
            next unless entry.scope == scope
            next unless key_for(base_key, entry.vary_fields, request_headers) == entry.key
            return entry
          end
          nil
        end
      end

      def fetch(key)
        @mutex.synchronize { @entries[key] }
      end

      # Stores a response. Returns the entry, or nil when the response must not
      # be stored at all.
      def put(base_key:, response:, request_headers:, scope:, source_id: nil, url: nil, now: Time.now)
        headers = Headers.for(response)
        return nil if CacheControl.no_store?(headers['cache-control'])

        vary_fields = vary_fields_for(headers)
        return nil if vary_fields.nil?

        key = key_for(base_key, vary_fields, request_headers)
        entry = Entry.new(
          base_key: base_key,
          key: key,
          response: response,
          scope: scope,
          vary_fields: vary_fields,
          received_at: SelfMetadata.received_at_for(headers, now),
          max_age: SelfMetadata.max_age_for(headers, now),
          source_id: source_id,
          url: url
        )

        @mutex.synchronize do
          @entries[key] = entry
          @by_base[base_key] << key unless @by_base[base_key].include?(key)
          evict!
        end
        entry
      end

      def delete(key)
        @mutex.synchronize do
          entry = @entries.delete(key)
          @by_base[entry.base_key].delete(key) if entry
          entry
        end
      end

      def clear
        @mutex.synchronize do
          @entries.clear
          @by_base.clear
        end
        self
      end

      def entries
        @mutex.synchronize { @entries.dup }
      end

      private

      def candidate_entries(base_key)
        @by_base[base_key].filter_map { |key| @entries[key] }
      end

      def vary_fields_for(headers)
        vary = headers['vary']
        return [] if vary.nil?
        names = vary.to_s.split(',').map { |name| name.strip.downcase }.reject(&:empty?)
        return nil if names.include?('*')
        names
      end

      def key_for(base_key, vary_fields, request_headers)
        return base_key if vary_fields.empty?

        parts = vary_fields.map do |name|
          "#{name}=#{header_value(request_headers, name)}"
        end
        "#{base_key}|#{parts.join('|')}"
      end

      def header_value(headers, name)
        return nil if headers.nil?
        key = headers.keys.find { |candidate| candidate.to_s.casecmp?(name) }
        key.nil? ? nil : headers[key].to_s
      end

      def evict!
        while @entries.size > @max_entries
          oldest_key, = @entries.min_by { |_key, entry| entry.stored_at }
          entry = @entries.delete(oldest_key)
          @by_base[entry.base_key].delete(oldest_key) if entry
        end
      end
    end
  end
end
