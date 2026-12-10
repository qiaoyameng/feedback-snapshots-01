# frozen_string_literal: true

module HTTParty
  module Reporting
    # Coordinates conditional fetching and evidence-based delivery for a
    # catalog.
    #
    # A 304 is recorded against the exact evidence whose validator was sent.
    # It can confirm that stored body for the same release, or leave an older
    # body as merely stale, but it never manufactures rows. Once a stale
    # validator has been tried for the catalogued release, the next poll
    # proceeds unconditionally so a genuinely new release can arrive.
    class Engine
      attr_reader :catalog, :store, :ledger, :receipts

      def initialize(catalog:, store: nil, fetcher: nil)
        @catalog = catalog
        @store = store || EvidenceStore.new
        @ledger = RequestLedger.new
        @receipts = ReceiptBook.new(catalog: catalog)
        @fetcher = fetcher
        @poll_count = 0
        @exhausted = {}
      end

      def fetcher=(callable)
        @fetcher = callable
      end

      # A full fetch revalidates every catalogued address, including regions
      # already settled. Pass only_outstanding: true to behave like poll.
      def fetch(only_outstanding: false)
        poll(force: !only_outstanding)
      end

      # Revalidate every catalogued region, including settled ones. A 304 here
      # still has to name the stored body it confirmed.
      def refresh
        poll(force: true)
      end

      def poll(force: false)
        @poll_count += 1
        pending = outstanding_regions(force: force)
        pending.group_by { |region| catalog.url_for(region) }.each do |url, regions|
          next if url.to_s.empty?

          execute(url, deduplicate_regions(regions))
        end
        self
      end

      def outstanding_regions(force: false)
        catalog.regions.reject do |region|
          !force && store.confirmed?(region, catalog.release_for(region))
        end
      end

      def confirmed_regions(release = nil)
        catalog.regions.select do |region|
          target = release || catalog.release_for(region)
          store.confirmed?(region, target)
        end
      end

      def confirmation_states
        catalog.regions.each_with_object({}) do |region, states|
          states[region.to_s] = store.confirmed?(region, catalog.release_for(region))
        end
      end

      def confirmed?(region)
        store.confirmed?(region, catalog.release_for(region))
      end

      def receipt_for(region)
        existing = receipts.for(region)
        return existing if existing && existing.evidence

        release = catalog.release_for(region)
        evidence = store.complete_for_release(region, release)
        return existing if evidence.nil?

        Receipt.new(
          region: region,
          release: release,
          url: catalog.url_for(region),
          status: 200,
          evidence: evidence,
          state: evidence.empty? ? :empty : :details
        )
      end

      def receipt_list
        catalog.regions.map { |region| receipt_for(region) }.compact
      end

      def summary
        Summary.build(catalog, receipt_list, store)
      end

      def ledger_entries
        ledger.to_a
      end

      def poll_count
        @poll_count
      end

      def to_h
        {
          catalog: catalog.to_h,
          confirmed: confirmation_states,
          receipts: receipt_list.map(&:to_h),
          summary: summary.to_h,
          ledger: ledger.to_a
        }
      end

      private

      def execute(url, regions)
        sent = sent_evidence(url, regions)
        headers = Conditional.request(sent, exhausted: exhausted_for(regions, sent))
        response = coerce_response(request(url, headers, regions), url)
        before = confirmation_states

        receipt_regions =
          if response.not_modified?
            apply_not_modified(url, regions, sent, response)
          elsif response.success?
            apply_success(url, regions, response)
          else
            apply_failure(url, regions, response)
          end

        # A region represented in the response always gets a receipt, even
        # when the response could not deliver a body for it.
        receipt_regions = regions if receipt_regions.empty?
        after = confirmation_states
        record_ledger(url, regions, sent, headers, response, before, after, receipt_regions)
        record_receipts(url, receipt_regions, response, sent, all_regions: regions)
      end

      def deduplicate_regions(regions)
        seen = {}
        regions.each_with_object([]) do |region, result|
          key = Reporting.region_key(region)
          next if seen[key]

          seen[key] = true
          result << region
        end
      end

      # One address may be catalogued for several regions. Choose the newest
      # evidence whose release is still current for at least one region, then
      # fall back to the newest evidence overall.
      def sent_evidence(_url, regions)
        candidates = regions.filter_map { |region| store.latest(region) }
        candidates.sort_by! { |item| item.fetched_at || Time.at(0) }
        candidates.reverse!

        current = candidates.find do |item|
          regions.any? { |region| item.same_release?(catalog.release_for(region)) }
        end
        return current unless current.nil?

        candidate = candidates.first
        candidate
      end

      # A stale validator is only worth sending once. If the server returned
      # 304 for it, the catalogued release still has no body, and repeating
      # that request cannot help. The next poll goes unconditional.
      def exhausted_for(regions, sent)
        return false if sent.nil? || sent.validator.empty?

        regions.all? do |region|
          next false unless @exhausted[Reporting.region_key(region)]

          !sent.same_release?(catalog.release_for(region))
        end
      end

      def request(url, headers, regions)
        raise ArgumentError, 'a fetcher is required' unless @fetcher

        if @fetcher.respond_to?(:call)
          if @fetcher.is_a?(Proc)
            parameters = @fetcher.parameters
            if @fetcher.arity == 1 && parameters.none? { |kind, _| kind == :opt || kind == :rest }
              @fetcher.call(url)
            else
              @fetcher.call(url, headers, regions)
            end
          elsif @fetcher.method(:call).arity == 1
            @fetcher.call(url)
          else
            @fetcher.call(url, headers, regions)
          end
        elsif @fetcher.respond_to?(:fetch)
          @fetcher.fetch(url)
        else
          raise ArgumentError, 'fetcher must respond to #call or #fetch'
        end
      end

      def coerce_response(value, url)
        return value if value.is_a?(FetchResponse)
        return value if value.respond_to?(:status) && value.respond_to?(:body) && value.respond_to?(:headers)

        if value.is_a?(Hash)
          value = value.transform_keys(&:to_sym)
          return FetchResponse.new(
            status: value.fetch(:status, value.fetch(:code, 200)),
            body: value[:body],
            headers: value[:headers] || {},
            url: value[:url] || url
          )
        end

        raise ArgumentError, "unsupported fetch response: #{value.class}"
      end

      def apply_not_modified(url, regions, sent, response)
        if sent.nil?
          regions.each do |region|
            store.record_marker(
              region: region,
              release: catalog.release_for(region),
              url: url,
              validator: response.validators,
              metadata: { reason: '304 without local evidence' }
            )
          end
          return regions
        end

        # The 304 proves the sent validator is still current. When that
        # evidence belongs to an older release, it confirms that old body
        # only; it must never be promoted to the release the catalog now
        # names. A region only gets a receipt when its own evidence was
        # actually confirmed.
        shared = catalog.shared_url?(url)
        receipt_regions = []
        regions.each do |region|
          own = shared ? store.latest(region) : sent
          next if own.nil?

          current = own.same_release?(catalog.release_for(region))
          if shared
            # Every region at a shared address needs a statement. Only the
            # region whose validator matched the one sent is confirmed;
            # another region's stored body is reported as stale evidence.
            receipt_regions << region
            exhausted!(region, own) unless own.validator == sent.validator
          elsif current
            store.put(marker_copy(own, response)) unless own.complete?
            receipt_regions << region
          else
            exhausted!(region, own)
          end
        end
        shared ? regions : (receipt_regions.empty? ? regions : receipt_regions)
      end

      def marker_copy(evidence, response)
        metadata = evidence.metadata.merge(reason: '304 confirmed marker without body')
        Evidence.new(
          region: evidence.region,
          release: evidence.release,
          url: evidence.url,
          validator: response.validators.empty? ? evidence.validator : response.validators,
          source_digest: evidence.source_digest,
          row_count: 0,
          metadata: metadata
        )
      end

      def exhausted!(region, sent)
        @exhausted[Reporting.region_key(region)] = true
        sent
      end

      def apply_success(url, regions, response)
        return shared_success(url, regions, response) if catalog.shared_url?(url)

        release = Reporting.release_from_response(response, catalog.common_release)
        regions.each do |region|
          target = release || catalog.release_for(region)
          body = response.body.to_s
          store.put(Evidence.new(
            region: region,
            release: target,
            url: url,
            body: body,
            validator: response.validators,
            source_digest: Digest::SHA256.hexdigest(body),
            row_count: TableParser.new(body).row_count,
            metadata: { status: response.status }
          ))
          @exhausted.delete(Reporting.region_key(region))
        end
        regions
      end

      # A shared address carries sections, and a section may only be handed
      # to the region it declares. A response that declares only A produces
      # a receipt for A only; B stays outstanding for a later poll.
      def shared_success(url, regions, response)
        release = Reporting.release_from_response(response, catalog.common_release)
        parser = TableParser.new(response.body.to_s)
        sections = parser.sections_for(regions, declared_only: true)
        delivered = []

        regions.each do |region|
          section = sections[Reporting.region_key(region)]
          next if section.nil?

          body = Reporting.canonical_section_body(section)
          store.put(Evidence.new(
            region: region,
            release: release || catalog.release_for(region),
            url: url,
            body: body,
            validator: response.validators,
            source_digest: Digest::SHA256.hexdigest(body),
            row_count: section.rows.length,
            metadata: {
              status: response.status,
              section: section.region,
              section_digest: section.digest,
              shared_response: true
            }
          ))
          @exhausted.delete(Reporting.region_key(region))
          delivered << region
        end

        delivered
      end

      def apply_failure(url, regions, response)
        regions.each do |region|
          store.record_marker(
            region: region,
            release: catalog.release_for(region),
            url: url,
            validator: response.validators,
            metadata: { status: response.status, error: true }
          )
        end
        regions
      end

      def record_ledger(url, regions, sent, headers, response, before, after, receipt_regions)
        entry = {
          sequence: ledger.length + 1,
          poll: @poll_count,
          url: url,
          regions: regions.map(&:to_s),
          receipts: receipt_regions.map(&:to_s),
          status: response.status,
          conditional: headers,
          evidence: sent && sent.identity,
          reused_evidence: response.not_modified? ? sent && sent.identity : nil,
          before: before,
          after: after,
          outstanding: after.reject { |_region, confirmed| confirmed }.keys,
          outcome: outcome(response, after)
        }
        ledger.append(entry)
      end

      def outcome(response, after)
        if response.not_modified?
          after.values.all? ? :confirmed : :unconfirmed
        elsif response.success?
          :stored
        else
          :error
        end
      end

      def record_receipts(url, regions, response, sent, all_regions: nil)
        shared = catalog.shared_url?(url)
        regions.each do |region|
          release = catalog.release_for(region)
          own = shared ? store.latest(region) : sent
          current = store.complete_for_release(region, release)
          actual =
            if response.not_modified? && own && own.same_release?(release)
              own
            else
              current || own
            end
          state = receipt_state(current, own, response, release, region)
          receipt = Receipt.new(
            region: region,
            release: release,
            url: url,
            status: response.status,
            evidence: actual,
            state: state,
            reason: receipt_reason(current, own, response, release)
          )
          receipts.store(receipt)
        end

        # A region that received no receipt in this response still needs a
        # statement. If it was part of the request but the response did not
        # address it, say so; a shared response cannot confirm it silently.
        represented = regions.map { |region| Reporting.region_key(region) }
        Array(all_regions).each do |region|
          key = Reporting.region_key(region)
          next if represented.include?(key)

          release = catalog.release_for(region)
          existing = receipt_for(region)
          next if existing && existing.delivered?

          receipts.store(Receipt.new(
            region: region,
            release: release,
            url: url,
            status: response.status,
            evidence: existing && existing.evidence,
            state: existing && existing.state || :unconfirmed,
            reason: existing && existing.reason || 'response did not address this region'
          ))
        end
        self
      end
      def receipt_state(current, sent, response, release, region = nil)
        if response.not_modified?
          if sent.nil? || sent.validator.empty?
            :marker_only
          elsif !sent.complete?
            :marker_only
          elsif sent.same_release?(release)
            :reused
          else
            :stale
          end
        elsif current
          current.empty? ? :empty : :details
        elsif response.success?
          :undeclared
        else
          :missing
        end
      end
      def receipt_reason(current, sent, response, release)
        return nil if current

        if response.not_modified?
          if sent && sent.complete? && !sent.same_release?(release)
            "304 reused #{sent.release} body, not #{release}"
          elsif sent && sent.complete?
            "304 confirmed #{sent.release} body"
          elsif sent
            "304 confirmed marker #{sent.digest}, not a body"
          else
            '304 without local evidence'
          end
        elsif response.success?
          'shared response declared no section'
        else
          "HTTP #{response.status} delivered no body"
        end
      end
    end
  end
end
