# frozen_string_literal: true

require "json"
require "digest"
require "fileutils"
require "set"
require "net/protocol"

require_relative "errors"
require_relative "data_encoding"
require_relative "sequence_set"

module Net
  class IMAP
    # Mailbox collection audit, range reconciliation and recovery.
    #
    # The collection interface displays a zero count which can come from three
    # different sources, and treating all zeros the same way loses mail:
    #
    # 1. {ZERO_COMPLETE_SEARCH_EMPTY}: a *complete* search (or a non-paginated
    #    fetch over the whole mailbox) matched nothing.  The box can be settled
    #    from its records as genuinely empty.
    # 2. {ZERO_PAGED_EMPTY_REMAINING}: a paginated page returned no items while
    #    a server receipt (for example the selected mailbox's `EXISTS` count or
    #    a `STATUS MESSAGES` response) still registers result positions beyond
    #    the requested page.  The zero describes only that page.
    # 3. {ZERO_COUNT_ONLY}: the server only declared a total count.  The concrete
    #    candidate positions (sequence numbers in the server-registered result
    #    ordering) have not been enumerated or verified.
    #
    # Pagination ranges are ordinal positions in the server-registered result
    # sequence.  Every page is kept with the association of the request and
    # range it actually belongs to.  A page whose covered range disagrees with
    # the request it arrived under keeps its original association and the
    # current page remains pending.  Ledgers are scoped by mailbox (and
    # connection/selection context), so overlapping sequence numbers from an
    # earlier mailbox state on a shared connection are never merged into a new
    # round.  Recovery requests only positions that are neither covered by a
    # correctly associated page nor confirmed in the persistent archive.
    #
    # The end-to-end checkable scenario for GSB1109-PERSONAL-63067 lives in
    # `examples/gsb1109_personal_63067/run_audit_recovery.rb`; its generated
    # ledgers and reports live under `reports/gsb1109-personal-63067/`.
    module MailboxCollect
      VERSION = "1.0.0"

      class Error < Net::IMAP::Error; end
      class TraceError < Error; end
      class AssociationError < Error; end
      class RecoveryError < Error; end

      ZERO_COMPLETE_SEARCH_EMPTY = :complete_search_empty
      ZERO_NONPAGED_FETCH_EMPTY = :nonpaged_fetch_empty
      ZERO_PAGED_EMPTY_REMAINING = :paged_empty_remaining
      ZERO_COUNT_ONLY = :count_only_unverified
      ZERO_MISMATCHED_PAGE = :mismatched_empty_page

      DEFAULT_FETCH_ATTRIBUTES = ["UID", "RFC822.SIZE", "BODY.PEEK[]"].freeze

      module RangeSupport
        module_function

        def normalize_range(value)
          return nil if value.nil?
          return value if value.is_a?(Range)
          if value.is_a?(Array) && value.size == 2 && value.first.is_a?(Numeric)
            return Range.new(value.first, value.last, false)
          end
          if value.is_a?(Numeric)
            return value..value
          end
          if value.respond_to?(:to_range)
            converted = value.to_range
            return converted if converted.is_a?(Range)
          end
          nil
        end

        def range_numbers(range)
          normalize_range(range)&.to_a || []
        end

        def sequence_set(value)
          return value if value.is_a?(Net::IMAP::SequenceSet)
          Net::IMAP::SequenceSet.new(value)
        end

        def sequence_set_string(value)
          sequence_set(value).to_s
        rescue Net::IMAP::DataFormatError
          value.to_s
        end

        def slug(text)
          sanitized = text.to_s.gsub(%r{[\\/:\*\?"<>\|[:cntrl:]]+}, "_")
          sanitized = sanitized.gsub(/\s+/, "_").gsub(/\A_+|_+\z/, "")
          return sanitized if sanitized && !sanitized.empty?
          Digest::SHA256.hexdigest(text.to_s)[0, 12]
        end

        def sha256_hex(bytes)
          Digest::SHA256.hexdigest(bytes.to_s.b)
        end
      end

      # One delivered candidate message, addressed by its ordinal position in the
      # server-registered result ordering.  For a sequence-number fetch on a
      # selected mailbox, `position` is the message sequence number (`seqno`).
      Message = Struct.new(:position, :seqno, :uid, :subject, :size, :sha256, :body,
                           keyword_init: true) do
        def initialize(**kwargs)
          super
          self.position ||= seqno
          self.seqno ||= position
        end

        def to_h
          {
            position: position, seqno: seqno, uid: uid, subject: subject,
            size: size, sha256: sha256
          }
        end
      end

      # The per-mailbox query representation that every resume must reuse.
      # `kind` is `:search` for a criteria search, `:sequence_fetch` for paged
      # sequence-number fetches, or `:nonpaged_fetch` for a whole-mailbox
      # fetch such as `FETCH 1:*`.
      QuerySpec = Struct.new(:mailbox, :kind, :criteria, :page_size, :pagination,
                             :attributes, keyword_init: true) do
        def canonical
          segments = ["mailbox=#{mailbox}", "kind=#{kind}"]
          segments << "criteria=#{criteria.inspect}" if criteria && !criteria.empty?
          segments << "page_size=#{page_size}" if page_size
          segments << "pagination=#{pagination || kind}"
          segments << "attributes=#{attributes.inspect}" if attributes && !attributes.empty?
          segments.join("; ")
        end

        def fixed_page_ranges(extent)
          return [] unless page_size.is_a?(Integer) && page_size > 0 && extent.to_i > 0
          numbers = (1..extent.to_i).to_a
          numbers.each_slice(page_size).map { |page_numbers| page_numbers.first..page_numbers.last }
        end
      end

      # A single recorded event from the prior collection run's request/response
      # records (or from a replay of a wire trace).  All range fields are stored
      # as `[first, last]` arrays so the trace is JSON serializable.
      Event = Struct.new(
        :kind, :seq, :conn, :mailbox, :arrived_mailbox, :tag, :request_id,
        :origin_request_id, :query_id, :page_index, :command, :set,
        :ordinal_range, :covered_range, :items, :empty, :complete, :exists,
        :source, :confirmed_remaining, :note, :position, :uid, :path, :sha256,
        keyword_init: true
      ) do
        def ordinal_range_value = RangeSupport.normalize_range(ordinal_range)
        def covered_range_value = RangeSupport.normalize_range(covered_range)
        def confirmed_remaining_value = RangeSupport.normalize_range(confirmed_remaining)

        def message_items
          (items || []).map do |item|
            item.is_a?(Message) ? item : Message.new(**item.transform_keys(&:to_sym))
          end
        end

        def to_h
          super.transform_values { |value|
            case value
            when Message then value.to_h
            when Array then value.map { |entry| entry.is_a?(Message) ? entry.to_h : entry }
            else value
            end
          }
        end
      end

      # An ordered, auditable collection trace.  Use the DSL methods
      # {#request}, {#page}, {#count}, {#switch} and {#archive_event} to record
      # the actual requests and receipts, or {.from_h}/{.from_json} to load a
      # serialized ledger.
      class Trace
        attr_reader :events, :queries, :source

        def initialize(events = [], queries = {}, source: "recorded-collection-log")
          @events = events
          @queries = queries
          @source = source
        end

        def self.build(source: "recorded-collection-log")
          trace = new([], {}, source: source)
          yield trace
          trace
        end

        def query_spec(spec)
          spec = QuerySpec.new(**spec) if spec.is_a?(Hash)
          @queries[spec.mailbox] = spec
          spec
        end

        def add(event)
          event.seq ||= @events.size
          @events << event
          event
        end

        def request(mailbox:, command:, set: nil, tag: nil, conn: "conn-1",
                    request_id: nil, query_id: nil, ordinal_range: nil,
                    page_index: nil, complete: false, note: nil)
          add(Event.new(
            kind: :request, mailbox: mailbox, conn: conn, tag: tag,
            request_id: request_id || "#{mailbox}##{@events.size}",
            query_id: query_id, page_index: page_index, command: command, set: set,
            ordinal_range: range_array(ordinal_range), complete: complete, note: note
          ))
        end

        def page(mailbox:, covered_range: nil, items: [], empty: false, tag: nil,
                 conn: "conn-1", request_id: nil, origin_request_id: nil,
                 query_id: nil, page_index: nil, arrived_mailbox: nil,
                 source: :program_log, note: nil, complete: false, set: nil,
                 ordinal_range: nil, command: nil)
          messages = items.map { |item| item.is_a?(Message) ? item : Message.new(**item) }
          add(Event.new(
            kind: :page, mailbox: mailbox, conn: conn, arrived_mailbox: arrived_mailbox,
            tag: tag, request_id: request_id, origin_request_id: origin_request_id,
            query_id: query_id, page_index: page_index, command: command, set: set,
            ordinal_range: range_array(ordinal_range),
            covered_range: range_array(covered_range), items: messages, empty: empty,
            complete: complete, source: source, note: note
          ))
        end

        def count(mailbox:, exists:, conn: "conn-1", tag: nil, source: :select,
                  confirmed_remaining: nil, note: nil)
          add(Event.new(
            kind: :count, mailbox: mailbox, conn: conn, tag: tag, exists: exists,
            source: source, confirmed_remaining: range_array(confirmed_remaining), note: note
          ))
        end

        def switch(conn:, from_mailbox:, to_mailbox:)
          add(Event.new(kind: :switch, conn: conn, mailbox: to_mailbox,
                        arrived_mailbox: to_mailbox, note: "select #{from_mailbox} -> #{to_mailbox}"))
        end

        def archive_event(mailbox:, position:, uid: nil, path: nil, sha256: nil, conn: "conn-1")
          add(Event.new(kind: :archive, mailbox: mailbox, conn: conn, position: position,
                         uid: uid, path: path, sha256: sha256))
        end

        def to_h
          {
            source: @source,
            queries: @queries.transform_values(&:to_h),
            events: @events.map(&:to_h)
          }
        end

        def to_json(*args)
          JSON.pretty_generate(to_h, *args)
        end

        def self.from_h(data)
          queries = (data["queries"] || {}).to_h do |mailbox, spec_hash|
            [mailbox, QuerySpec.new(**spec_hash.transform_keys(&:to_sym))]
          end
          events = (data["events"] || []).map do |hash|
            symbolized = hash.transform_keys(&:to_sym)
            symbolized[:kind] = symbolized[:kind].to_sym if symbolized[:kind].is_a?(String)
            items = (symbolized[:items] || []).map { |item| Message.new(**item.transform_keys(&:to_sym)) }
            Event.new(**symbolized.merge(items: items))
          end
          new(events, queries, source: data["source"] || "recorded-collection-log")
        end

        def self.from_json(json)
          from_h(JSON.parse(json))
        end

        private

        def range_array(range)
          normalized = RangeSupport.normalize_range(range)
          normalized ? [normalized.begin, normalized.end] : nil
        end
      end

      # Durable archive of messages whose download and attachment bytes have
      # already been confirmed.  Recovery consults this store before issuing any
      # fetch, so archived numbers are never re-read.  With `root:` the
      # confirmations are persisted as sidecar JSON plus message bytes; without
      # a root the store is in-memory (tests).
      class ArchiveStore
        Entry = Struct.new(:mailbox, :position, :seqno, :uid, :sha256,
                           :message_file, :source, :confirmed_at, keyword_init: true)

        def initialize(root: nil)
          @root = root
          @memory = {}
          @entries = []
          FileUtils.mkdir_p(root) if root
          load_sidecars! if root
        end

        attr_reader :root, :entries

        def confirmed?(mailbox, position)
          key = key_for(mailbox, position)
          return true if @memory.key?(key)
          sidecar = sidecar_path(mailbox, position)
          if @root && File.file?(sidecar)
            entry = read_entry(sidecar)
            @memory[key] = entry
            @entries << entry unless @entries.any? { |existing| existing.mailbox == mailbox && existing.position == position }
            return true
          end
          false
        end

        def entry(mailbox, position)
          return @memory[key_for(mailbox, position)] if @memory.key?(key_for(mailbox, position))
          confirmed?(mailbox, position)
          @memory[key_for(mailbox, position)]
        end

        def confirmed_positions(mailbox)
          positions = @entries.select { |entry| entry.mailbox == mailbox }.map(&:position)
          if @root
            Dir.glob(File.join(mailbox_dir(mailbox), "*.json")).each do |sidecar|
              position = File.basename(sidecar, ".json").to_i
              positions << position if position > 0
            end
          end
          positions.uniq.sort
        end

        def seed_message!(mailbox, position, body, seqno: nil, uid: nil,
                          subject: nil, source: "prior-run")
          message = Message.new(
            position: position, seqno: seqno || position, uid: uid,
            subject: subject, size: body.to_s.bytesize,
            sha256: RangeSupport.sha256_hex(body), body: body.to_s
          )
          write_entry!(mailbox, message, source: source)
          message
        end

        def confirm_message!(mailbox, message, source: "recovery")
          message.position ||= message.seqno
          message.seqno ||= message.position
          body = message.body
          message.sha256 ||= RangeSupport.sha256_hex(body.to_s) if body
          message.size ||= body.to_s.bytesize if body
          write_entry!(mailbox, message, source: source)
        end

        def archived_request_numbers(mailbox, numbers)
          numbers.select { |number| confirmed?(mailbox, number) }
        end

        private

        def key_for(mailbox, position)
          [mailbox, position].freeze
        end

        def mailbox_dir(mailbox)
          dir = File.join(@root, RangeSupport.slug(mailbox))
          FileUtils.mkdir_p(dir)
          dir
        end

        def message_path(mailbox, position)
          File.join(mailbox_dir(mailbox), "#{position}.message")
        end

        def sidecar_path(mailbox, position)
          File.join(mailbox_dir(mailbox), "#{position}.json")
        end

        def write_entry!(mailbox, message, source:)
          key = key_for(mailbox, message.position)
          message_file = nil
          if @root
            message_file = "#{message.position}.message"
            File.write(message_path(mailbox, message.position), message.body.to_s)
            entry = Entry.new(
              mailbox: mailbox, position: message.position, seqno: message.seqno,
              uid: message.uid, sha256: message.sha256, message_file: message_file,
              source: source, confirmed_at: Time.now.utc.iso8601
            )
            File.write(sidecar_path(mailbox, message.position), JSON.pretty_generate(entry.to_h))
          else
            entry = Entry.new(
              mailbox: mailbox, position: message.position, seqno: message.seqno,
              uid: message.uid, sha256: message.sha256, message_file: nil,
              source: source, confirmed_at: Time.now.utc.iso8601
            )
          end
          @memory[key] = entry
          @entries.reject! { |existing| existing.mailbox == mailbox && existing.position == message.position }
          @entries << entry
          entry
        end

        def read_entry(sidecar)
          data = JSON.parse(File.read(sidecar)).transform_keys(&:to_sym)
          Entry.new(**data)
        end

        def load_sidecars!
          Dir.glob(File.join(@root, "*", "*.json")).sort.each do |sidecar|
            entry = read_entry(sidecar)
            @memory[key_for(entry.mailbox, entry.position)] = entry
            @entries << entry
          end
        end
      end

      # The reconciled account for one mailbox.  Populated by {Auditor}.
      class MailboxAudit
        attr_reader :mailbox, :conn, :requests, :pages, :counts, :archive_events,
                    :findings, :mismatched_pages, :foreign_arrivals, :cross_scope_routed,
                    :matched_positions, :verified_empty_complete, :confirmed_remaining_ranges,
                    :notes, :audit_confirmed_positions, :audit_archived_positions,
                    :audit_unconfirmed_positions
        attr_accessor :extent, :settlement, :query

        def initialize(mailbox:, conn:, archive:)
          @mailbox = mailbox
          @conn = conn
          @archive = archive
          @query = nil
          @requests = []
          @pages = []
          @counts = []
          @archive_events = []
          @findings = []
          @mismatched_pages = []
          @foreign_arrivals = []
          @cross_scope_routed = []
          @matched_positions = Set.new
          @verified_empty_complete = []
          @confirmed_remaining_ranges = []
          @extent = nil
          @settlement = :open_recovery
          @notes = []
          @audit_confirmed_positions = []
          @audit_archived_positions = []
          @audit_unconfirmed_positions = nil
        end

        def snapshot_accounting!
          @audit_archived_positions = archived_positions.sort
          @audit_confirmed_positions = confirmed_positions.to_a.sort
          @audit_unconfirmed_positions = unconfirmed_positions&.to_a&.sort
        end

        def archived_positions
          @archive.confirmed_positions(mailbox)
        end

        def confirmed_positions
          @matched_positions | archived_positions.to_set
        end

        def unconfirmed_positions
          return nil unless extent.is_a?(Integer) && extent > 0
          (1..extent).to_set - confirmed_positions
        end

        def complete_empty_search?
          @verified_empty_complete.any? { |record| record[:kind] == ZERO_COMPLETE_SEARCH_EMPTY }
        end

        def complete_empty_fetch?
          @verified_empty_complete.any? { |record| record[:kind] == ZERO_NONPAGED_FETCH_EMPTY }
        end

        def to_h
          {
            mailbox: mailbox,
            conn: conn,
            query_representation: query&.canonical,
            query: query&.to_h,
            extent_declared: extent,
            count_receipts: counts.map(&:to_h),
            requests: requests.map(&:to_h),
            pages: pages.map(&:to_h),
            mismatched_pages: mismatched_pages.map(&:to_h),
            cross_scope_routed: cross_scope_routed.map(&:to_h),
            foreign_arrivals: foreign_arrivals.map(&:to_h),
            findings: findings.map(&:to_h),
            confirmed_positions: audit_confirmed_positions,
            archived_positions: audit_archived_positions,
            matched_positions: matched_positions.to_a.sort,
            confirmed_remaining_ranges: confirmed_remaining_ranges.map { |range| [range.begin, range.end] },
            unconfirmed_positions: audit_unconfirmed_positions,
            settlement: settlement,
            notes: notes
          }
        end
      end

      # The result of auditing a {Trace}: one {MailboxAudit} per mailbox plus
      # global cross-scope routing notes.
      class AuditResult
        attr_reader :trace, :archive, :mailboxes, :cross_scope_events, :generated_at

        def initialize(trace:, archive:, mailboxes:)
          @trace = trace
          @archive = archive
          @mailboxes = mailboxes # ordered Hash mailbox => MailboxAudit
          @cross_scope_events = []
          @generated_at = Time.now.utc
        end

        def [](mailbox)
          @mailboxes[mailbox]
        end

        def open_mailboxes
          @mailboxes.values.reject { |ledger| ledger.settlement == :closed_confirmed_empty }
        end

        def closed_mailboxes
          @mailboxes.values.select { |ledger| ledger.settlement == :closed_confirmed_empty }
        end

        def to_h
          {
            module: "Net::IMAP::MailboxCollect",
            version: VERSION,
            generated_at: @generated_at.iso8601,
            trace_source: trace.source,
            mailboxes: mailboxes.values.map(&:to_h),
            cross_scope_events: cross_scope_events
          }
        end
      end

      # Reconciles a recorded {Trace} into per-mailbox {MailboxAudit} accounts.
      #
      # Association rules implemented here:
      # * a page is attributed to the mailbox recorded as its origin scope, never
      #   to the mailbox currently selected on the shared connection;
      # * a page is linked to its request by tag/request id, but content coverage
      #   is checked against the requested ordinal range;
      # * a coverage disagreement is recorded as a mismatch and never closes the
      #   current range; the page keeps its original range association;
      # * bounded empty pages never settle a range (only a complete search or a
      #   whole-mailbox non-paginated fetch can prove a genuinely empty box);
      # * COUNT receipts set the registered extent but never verify positions.
      class Auditor
        def initialize(trace, archive: ArchiveStore.new)
          @trace = trace
          @archive = archive
        end

        def audit
          mailboxes = {}
          @trace.events.each do |event|
            next unless event.mailbox
            mailboxes[event.mailbox] ||= MailboxAudit.new(
              mailbox: event.mailbox, conn: event.conn, archive: @archive
            )
          end
          @trace.queries.each do |mailbox, spec|
            mailboxes[mailbox]&.query = spec
          end

          requests_by_tag = {}
          requests_by_id = {}
          current_mailbox_by_conn = {}

          @trace.events.each do |event|
            case event.kind
            when :switch
              current_mailbox_by_conn[event.conn] = event.mailbox
            when :count
              ledger = mailboxes[event.mailbox]
              ledger.counts << event
              apply_count(ledger, event)
            when :request
              ledger = mailboxes[event.mailbox]
              record = RequestRecord.from_event(event)
              ledger.requests << record
              requests_by_tag[[event.conn, event.tag]] = record if event.tag
              requests_by_id[event.request_id] = record if event.request_id
              ledger.query ||= infer_query(event)
            when :archive
              mailboxes[event.mailbox]&.archive_events << event
            when :page
              route_page(event, mailboxes, requests_by_tag, requests_by_id, current_mailbox_by_conn)
            end
          end

          mailboxes.each_value { |ledger| finalize_ledger(ledger) }
          AuditResult.new(trace: @trace, archive: @archive, mailboxes: mailboxes)
        end

        private

        RequestRecord = Struct.new(:id, :tag, :conn, :mailbox, :command, :set,
                                   :ordinal_range, :page_index, :complete, :query_id,
                                   keyword_init: true) do
          def self.from_event(event)
            new(
              id: event.request_id, tag: event.tag, conn: event.conn, mailbox: event.mailbox,
              command: event.command, set: event.set, ordinal_range: event.ordinal_range_value,
              page_index: event.page_index, complete: event.complete, query_id: event.query_id
            )
          end

          def to_h
            {
              id: id, tag: tag, conn: conn, mailbox: mailbox, command: command, set: set,
              ordinal_range: ordinal_range ? [ordinal_range.begin, ordinal_range.end] : nil,
              page_index: page_index, complete: complete, query_id: query_id
            }
          end
        end

        PageAccount = Struct.new(:event, :association, :reason, :wire_request_id,
                                 :origin_request_id, :content_range, :items,
                                 :wire_range, :origin_range,
                                 keyword_init: true) do
          def range_pair(range)
            range ? [range.begin, range.end] : nil
          end

          def to_h
            {
              seq: event.seq, mailbox: event.mailbox, arrived_mailbox: event.arrived_mailbox,
              tag: event.tag, request_id: event.request_id, origin_request_id: origin_request_id,
              command: event.command, set: event.set,
              requested_range: range_pair(event.ordinal_range_value),
              wire_request_range: range_pair(wire_range),
              origin_request_range: range_pair(origin_range),
              covered_range: range_pair(content_range),
              empty: event.empty, complete: event.complete, source: event.source,
              association: association, reason: reason,
              items: items.map(&:to_h), note: event.note
            }
          end
        end

        def apply_count(ledger, event)
          if event.exists.is_a?(Integer)
            ledger.extent = event.exists if ledger.extent.nil? || event.exists > ledger.extent
          end
          remaining = event.confirmed_remaining_value
          if remaining
            ledger.confirmed_remaining_ranges << remaining unless ledger.confirmed_remaining_ranges.include?(remaining)
          end
        end

        def infer_query(event)
          kind =
            if event.command.to_s =~ /\ASEARCH\b/i || event.command.to_s =~ /\AUID\s+SEARCH\b/i
              :search
            elsif event.complete && event.set.to_s =~ /\A1:\*\z/
              :nonpaged_fetch
            else
              :sequence_fetch
            end
          range = event.ordinal_range_value
          page_size = range ? range.end - range.begin + 1 : nil
          QuerySpec.new(
            mailbox: event.mailbox, kind: kind,
            criteria: event.command.to_s =~ /SEARCH/i ? event.set : nil,
            page_size: page_size, pagination: page_size ? :fixed_pages : kind,
            attributes: MailboxCollect::DEFAULT_FETCH_ATTRIBUTES
          )
        end

        def route_page(event, mailboxes, requests_by_tag, requests_by_id, current_by_conn)
          origin_ledger = mailboxes[event.mailbox]
          raise TraceError, "page event #{event.seq} references unknown mailbox #{event.mailbox.inspect}" unless origin_ledger

          wire_request =
            (event.tag && requests_by_tag[[event.conn, event.tag]]) ||
            (event.request_id && requests_by_id[event.request_id])
          origin_request =
            (event.origin_request_id && requests_by_id[event.origin_request_id]) ||
            wire_request ||
            (event.request_id && requests_by_id[event.request_id])

          content_range = event.covered_range_value
          content_range ||= begin
            positions = event.message_items.map(&:position).compact
            positions.any? ? positions.min..positions.max : nil
          end
          content_range ||= origin_request&.ordinal_range

          cross_scope = event.arrived_mailbox && event.arrived_mailbox != event.mailbox
          if cross_scope && mailboxes[event.arrived_mailbox]
            mailboxes[event.arrived_mailbox].foreign_arrivals << {
              seq: event.seq, conn: event.conn, origin_mailbox: event.mailbox,
              arrived_mailbox: event.arrived_mailbox, tag: event.tag,
              request_id: event.request_id, covered_range: content_range && [content_range.begin, content_range.end],
              item_positions: event.message_items.map(&:position),
              item_uids: event.message_items.map(&:uid),
              action: "routed_to_origin_ledger"
            }
          end

          items = event.message_items

          association, reason = classify_association(event, wire_request, origin_request, content_range, items, cross_scope)

          account = PageAccount.new(
            event: event, association: association, reason: reason,
            wire_request_id: wire_request&.id || event.request_id,
            origin_request_id: origin_request&.id || event.origin_request_id,
            content_range: content_range, items: items,
            wire_range: wire_request&.ordinal_range,
            origin_range: origin_request&.ordinal_range
          )
          origin_ledger.pages << account

          case association
          when :matched_delivered, :duplicate_stale
            items.each { |message| origin_ledger.matched_positions.add(message.position) }
            if association == :duplicate_stale
              origin_ledger.cross_scope_routed << account.to_h
            end
          when :complete_empty
            effective_command = event.command || origin_request&.command || wire_request&.command
            kind = effective_command.to_s =~ /SEARCH/i ? ZERO_COMPLETE_SEARCH_EMPTY : ZERO_NONPAGED_FETCH_EMPTY
            origin_ledger.verified_empty_complete << { kind: kind, seq: event.seq, tag: event.tag,
                                                       request_id: account.origin_request_id }
          when :range_mismatch
            origin_ledger.mismatched_pages << account
          when :stale_foreign
            origin_ledger.cross_scope_routed << account.to_h
          when :matched_empty_bounded
            # Bounded empty pages are recorded but never close their range.
            origin_ledger.notes << "seq #{event.seq}: bounded empty page #{content_range&.begin}..#{content_range&.end} not treated as coverage"
          end
        end

        def classify_association(event, wire_request, origin_request, content_range, items, cross_scope)
          expected = wire_request&.ordinal_range || origin_request&.ordinal_range

          if items.any?
            if expected.nil?
              return cross_scope ? [:duplicate_stale, "old page from #{event.mailbox} replayed after mailbox switch; same origin association"] :
                                  [:matched_delivered, "items delivered without a recorded requested range; positions recorded as covered"]
            end
            if items.all? { |message| expected.cover?(message.position) }
              return cross_scope ? [:duplicate_stale, "old page from #{event.mailbox} replayed after mailbox switch; same origin association"] :
                                  [:matched_delivered, "items within requested ordinal range #{expected.begin}..#{expected.end}"]
            end
            return [:range_mismatch, "returned positions #{items.map(&:position).inspect} outside requested range #{expected&.begin}..#{expected&.end}"]
          end

          if event.complete || (wire_request&.complete) || (origin_request&.complete)
            return [:complete_empty, "complete query returned zero results"]
          end

          if event.covered_range_value && expected && ranges_disagree?(event.covered_range_value, expected)
            return [:range_mismatch,
                    "empty page covers #{event.covered_range_value.begin}..#{event.covered_range_value.end} but current request ranges #{expected.begin}..#{expected.end}; original association retained"]
          end

          if cross_scope
            return [:stale_foreign, "empty old response from #{event.mailbox} arrived while #{event.arrived_mailbox} selected; kept on origin ledger"]
          end

          [:matched_empty_bounded, "empty bounded page for range #{content_range&.begin}..#{content_range&.end}; extent receipt still registers later positions"]
        end

        def ranges_disagree?(actual, expected)
          actual.begin != expected.begin || actual.end != expected.end
        end

        def finalize_ledger(ledger)
          if ledger.complete_empty_search? || ledger.complete_empty_fetch?
            if ledger.extent.nil? || ledger.extent.zero? || ledger.complete_empty_search?
              ledger.settlement = :closed_confirmed_empty
            end
            add_finding(ledger, ZERO_COMPLETE_SEARCH_EMPTY,
                        "complete search/fetch record has zero matches; box is settleable from records",
                        evidence: ledger.verified_empty_complete)
          end

          if ledger.mismatched_pages.any?
            add_finding(ledger, ZERO_MISMATCHED_PAGE,
                        "a returned empty page disagrees with its current request range; it keeps its original association and the current page stays pending",
                        evidence: ledger.mismatched_pages.map(&:to_h))
            ledger.settlement = :recovery_required if ledger.settlement == :open_recovery
          end

          bounded_empties = ledger.pages.select { |page| page.association == :matched_empty_bounded }
          paged_remaining = bounded_empties.any? &&
                             ledger.extent.to_i > bounded_empties.map { |page| page.content_range&.end || 0 }.max.to_i
          if paged_remaining
            add_finding(ledger, ZERO_PAGED_EMPTY_REMAINING,
                        "paginated page(s) empty but COUNT receipt registers positions beyond the page; zero is page-scoped only",
                        evidence: { extent_declared: ledger.extent,
                                    empty_pages: bounded_empties.map(&:to_h) })
            ledger.settlement = :recovery_required
          end

          count_declares_total_only =
            ledger.counts.any? { |count| count.exists.is_a?(Integer) } &&
            ledger.matched_positions.to_a.sort != (1..(ledger.extent || 0)).to_a
          if count_declares_total_only && !paged_remaining && ledger.settlement != :closed_confirmed_empty
            unverified = ledger.unconfirmed_positions
            if unverified&.any?
              add_finding(ledger, ZERO_COUNT_ONLY,
                          "only a total COUNT is declared; candidate positions #{unverified.to_a.join(",")} are not individually verified",
                          evidence: { count_receipts: ledger.counts.map(&:to_h),
                                      unconfirmed_positions: unverified.to_a })
              ledger.settlement = :recovery_required
            end
          end

          if ledger.settlement == :open_recovery && ledger.unconfirmed_positions&.empty?
            ledger.settlement = :closed_fully_verified
          end

          ledger.snapshot_accounting!
        end

        def add_finding(ledger, kind, reason, evidence:)
          ledger.findings << Finding.new(kind: kind, mailbox: ledger.mailbox, reason: reason, evidence: evidence)
        end
      end

      # A classified zero source with the evidence that supports it.
      Finding = Struct.new(:kind, :mailbox, :reason, :evidence, keyword_init: true) do
        def to_h
          { kind: kind, mailbox: mailbox, reason: reason, evidence: evidence }
        end
      end

      # One concrete recovery request for a mailbox.
      RecoveryAction = Struct.new(:mailbox, :conn, :query, :kind, :sequence_set,
                                   :ordinal_range, :positions, :reason, :page_index,
                                   keyword_init: true) do
        def to_h
          {
            mailbox: mailbox, conn: conn, kind: kind, command: "FETCH",
            query_representation: query&.canonical,
            sequence_set: sequence_set,
            ordinal_range: ordinal_range ? [ordinal_range.begin, ordinal_range.end] : nil,
            positions: positions, reason: reason, page_index: page_index
          }
        end
      end

      # The computed recovery plan: exact requests (in order) plus the numbers
      # skipped because they are persistently archived.
      class RecoveryPlan
        attr_reader :actions, :skipped_archived, :mailbox_plans

        def initialize(actions:, skipped_archived:, mailbox_plans:)
          @actions = actions
          @skipped_archived = skipped_archived
          @mailbox_plans = mailbox_plans
        end

        def requests_for(mailbox)
          actions.select { |action| action.mailbox == mailbox }
        end

        def to_h
          {
            actions: actions.map(&:to_h),
            skipped_archived: skipped_archived,
            mailbox_plans: mailbox_plans
          }
        end
      end

      # Builds the accurate补取 plan from an {AuditResult}.  COUNT is never used
      # as coverage: only correctly associated pages and persistent archive
      # confirmations remove positions from the plan.
      class RecoveryPlanner
        def initialize(audit, archive:)
          @audit = audit
          @archive = archive
        end

        def plan
          actions = []
          skipped = {}
          mailbox_plans = {}

          @audit.mailboxes.each_value do |ledger|
            next if ledger.settlement == :closed_confirmed_empty

            spec = ledger.query || infer_spec(ledger)
            archived = @archive.confirmed_positions(ledger.mailbox).to_set
            matched = ledger.matched_positions.to_set
            already_confirmed = archived | matched

            universe = universe_positions(ledger)
            outstanding = universe - already_confirmed
            skipped[ledger.mailbox] = archived.to_a.sort

            mailbox_plan = {
              extent_declared: ledger.extent,
              universe_positions: universe.to_a.sort,
              archived_positions: archived.to_a.sort,
              matched_positions: matched.to_a.sort,
              outstanding_positions: outstanding.to_a.sort,
              actions: []
            }

            groups = group_outstanding(ledger, spec, outstanding, universe)
            groups.each_with_index do |group, index|
              numbers = group[:numbers]
              set_string =
                if group[:range] && numbers.sort == group[:range].to_a
                  RangeSupport.sequence_set_string(group[:range])
                else
                  RangeSupport.sequence_set_string(numbers)
                end
              action = RecoveryAction.new(
                mailbox: ledger.mailbox, conn: ledger.conn, query: spec,
                kind: :fetch_positions, sequence_set: set_string,
                ordinal_range: group[:range] || (numbers.min..numbers.max),
                positions: numbers.sort, page_index: index + 1,
                reason: group[:reason]
              )
              actions << action
              mailbox_plan[:actions] << action.to_h
            end

            mailbox_plans[ledger.mailbox] = mailbox_plan
          end

          RecoveryPlan.new(actions: actions, skipped_archived: skipped, mailbox_plans: mailbox_plans)
        end

        private

        def universe_positions(ledger)
          universe = Set.new
          ledger.confirmed_remaining_ranges.each { |range| universe.merge(range.to_a) }
          if ledger.extent.is_a?(Integer) && ledger.extent > 0
            universe.merge(1..ledger.extent)
          end
          if universe.empty?
            ledger.requests.each do |request|
              universe.merge(request.ordinal_range.to_a) if request.ordinal_range
            end
          end
          universe
        end

        def infer_spec(ledger)
          first_request = ledger.requests.first
          page_size = first_request&.ordinal_range &&
                      first_request.ordinal_range.end - first_request.ordinal_range.begin + 1
          QuerySpec.new(
            mailbox: ledger.mailbox, kind: :sequence_fetch, page_size: page_size || 2,
            pagination: :fixed_pages, attributes: DEFAULT_FETCH_ATTRIBUTES
          )
        end

        def group_outstanding(ledger, spec, outstanding, universe)
          return [] if outstanding.empty?

          groups = []
          tail_ranges = ledger.confirmed_remaining_ranges
          if spec.pagination == :tail_window && tail_ranges.any?
            tail_ranges.each do |range|
              numbers = range.to_a & outstanding.to_a
              next if numbers.empty?
              groups << { range: range, numbers: numbers,
                          reason: "server-confirmed remaining registered range #{range.begin}:#{range.end}" }
            end
            covered_by_tail = tail_ranges.flat_map(&:to_a).to_set
            remainder = outstanding - covered_by_tail
            groups.concat(fixed_groups(spec, ledger.extent, remainder)) if remainder.any?
          else
            groups.concat(fixed_groups(spec, ledger.extent || universe.max, outstanding))
          end
          groups.sort_by { |group| group[:numbers].min }
        end

        def fixed_groups(spec, extent, outstanding)
          page_ranges = spec.fixed_page_ranges(extent)
          if page_ranges.empty?
            return [{ range: nil, numbers: outstanding.to_a.sort, reason: "single recovery fetch for outstanding positions" }]
          end
          groups = []
          page_ranges.each do |page_range|
            numbers = page_range.to_a & outstanding.to_a
            next if numbers.empty?
            groups << { range: page_range, numbers: numbers,
                        reason: "resume #{spec.mailbox} own page representation (#{page_range.begin}:#{page_range.end})" }
          end
          accounted = page_ranges.flat_map(&:to_a).to_set
          leftover = outstanding - accounted
          if leftover.any?
            groups << { range: nil, numbers: leftover.to_a.sort, reason: "outstanding tail beyond declared page grid" }
          end
          groups
        end
      end

      # Duck-typed fetch result normalization used by {RecoveryRunner}.
      FetchedMessage = Struct.new(:position, :seqno, :uid, :body, :size, :subject,
                                  keyword_init: true) do
        def initialize(**kwargs)
          super
          self.position ||= seqno
          self.seqno ||= position
        end

        def sha256
          body ? RangeSupport.sha256_hex(body) : nil
        end
      end

      # Executes a {RecoveryPlan} against a connection-like object.  The
      # connection only needs `#select(mailbox)` and `#fetch(set, attributes)`
      # (the real `Net::IMAP` client satisfies this via {NetIMAPAdapter}).
      # Every returned page is checked against the requested range; mismatched
      # or empty recovery pages are retried and never recorded as resolved.
      class RecoveryRunner
        MAX_ATTEMPTS = 2

        def initialize(connection, archive:)
          @connection = connection
          @archive = archive
        end

        def run(plan)
          result = RecoveryResult.new
          selected = nil
          tag_number = 0

          plan.actions.each do |action|
            if selected != action.mailbox
              @connection.select(action.mailbox)
              selected = action.mailbox
              result.record_request(phase: :select, mailbox: action.mailbox,
                                     sequence_set: nil, detail: "select #{action.mailbox} on shared connection")
            end

            attempt = 0
            loop do
              tag_number += 1
              correlation_tag = "RCV#{format("%04d", tag_number)}"
              result.record_request(
                phase: :fetch, mailbox: action.mailbox, correlation_tag: correlation_tag,
                sequence_set: action.sequence_set, positions: action.positions,
                attributes: action.query&.attributes || DEFAULT_FETCH_ATTRIBUTES,
                attempt: attempt + 1, reason: action.reason
              )

              fetched = @connection.fetch(action.sequence_set,
                                          action.query&.attributes || DEFAULT_FETCH_ATTRIBUTES)
              messages = normalize_messages(fetched)
              violation = validate_range(action, messages)

              if violation
                result.anomalies << {
                  mailbox: action.mailbox, sequence_set: action.sequence_set,
                  correlation_tag: correlation_tag, attempt: attempt + 1,
                  kind: :range_violation, detail: violation,
                  returned_positions: messages.map(&:seqno)
                }
                attempt += 1
                next if attempt < MAX_ATTEMPTS
                result.unresolved_actions << action.to_h
                break
              end

              if messages.empty?
                result.anomalies << {
                  mailbox: action.mailbox, sequence_set: action.sequence_set,
                  correlation_tag: correlation_tag, attempt: attempt + 1,
                  kind: :empty_recovery_page,
                  detail: "recovery fetch returned no messages for outstanding range"
                }
                attempt += 1
                next if attempt < MAX_ATTEMPTS
                result.unresolved_actions << action.to_h
                break
              end

              messages.each do |message|
                @archive.confirm_message!(action.mailbox, message, source: "recovery")
                result.add_resolved(action.mailbox, message.position || message.seqno, message)
              end
              break
            end
          end

          result.finish!(@archive)
          result
        end

        private

        def normalize_messages(fetched)
          Array(fetched).map do |item|
            if item.is_a?(FetchedMessage) || item.is_a?(Message)
              message = item
              body = message.body
              uid = message.uid
              subject = message.subject
              size = message.size
              seqno = message.seqno || message.position
            else
              seqno = item.respond_to?(:seqno) ? item.seqno : item[:seqno]
              attr = item.respond_to?(:attr) ? item.attr : (item[:attr] || {})
              attr = attr.transform_keys(&:to_s)
              uid = attr["UID"] || (item.respond_to?(:uid) ? item.uid : item[:uid])
              body = attr["BODY[]"] || attr["BODY.PEEK[]"] || attr["RFC822"] ||
                     (item.respond_to?(:body) ? item.body : nil)
              subject = attr["SUBJECT"] || (item.respond_to?(:subject) ? item.subject : nil)
              size = attr["RFC822.SIZE"] || body&.bytesize
            end
            FetchedMessage.new(
              seqno: seqno, position: seqno, uid: uid && uid.to_i,
              body: body, size: size, subject: subject
            )
          end
        end

        def validate_range(action, messages)
          requested_numbers = RangeSupport.sequence_set(action.sequence_set).numbers.to_set
          returned = messages.map(&:seqno)
          outside = returned.reject { |number| requested_numbers.include?(number) }
          return "returned sequence numbers #{outside.inspect} outside requested set #{action.sequence_set}" if outside.any?
          nil
        end
      end

      # Outcome of {RecoveryRunner#run}: exact requests issued, numbers resolved
      # and archived, anomalies, and whatever remains unconfirmed.
      class RecoveryResult
        attr_reader :started_at, :finished_at, :requests, :anomalies,
                    :unresolved_actions, :resolved_by_mailbox, :archived_writes

        def initialize
          @started_at = Time.now.utc
          @finished_at = nil
          @requests = []
          @anomalies = []
          @unresolved_actions = []
          @resolved_by_mailbox = Hash.new { |hash, key| hash[key] = [] }
          @archived_writes = 0
        end

        def record_request(entry)
          @requests << entry
        end

        def add_resolved(mailbox, position, message)
          @resolved_by_mailbox[mailbox] << {
            position: position, seqno: message.seqno, uid: message.uid,
            subject: message.subject, sha256: message.respond_to?(:sha256) ? message.sha256 : nil
          }
          @archived_writes += 1
        end

        def resolved_positions(mailbox)
          @resolved_by_mailbox[mailbox].map { |entry| entry[:position] }.sort
        end

        def success?
          anomalies.empty? && unresolved_actions.empty?
        end

        def finish!(archive)
          @finished_at = Time.now.utc
          @archive = archive
        end

        def remaining_unconfirmed(audit)
          remaining = {}
          audit.mailboxes.each_value do |ledger|
            next if ledger.settlement == :closed_confirmed_empty
            confirmed = ledger.matched_positions | @archive.confirmed_positions(ledger.mailbox).to_set
            if ledger.extent.is_a?(Integer) && ledger.extent > 0
              remaining[ledger.mailbox] = (1..ledger.extent).to_set - confirmed
            else
              remaining[ledger.mailbox] = []
            end
          end
          remaining.transform_values { |positions| positions.to_a.sort }
        end

        def to_h(audit: nil)
          {
            started_at: @started_at.iso8601,
            finished_at: @finished_at&.iso8601,
            success: success?,
            requests: @requests,
            anomalies: @anomalies,
            unresolved_actions: @unresolved_actions,
            resolved_by_mailbox: @resolved_by_mailbox.transform_values { |entries| entries.sort_by { |e| e[:position] } },
            archived_writes: @archived_writes,
            remaining_unconfirmed: audit ? remaining_unconfirmed(audit) : nil
          }
        end
      end

      # Adapter around a real `Net::IMAP` client so the runner can drive the
      # actual gem connection.  `Net::IMAP#fetch` already correlates tagged
      # responses to the command tag and returns only that command's
      # `FetchData`; the runner additionally validates the returned range.
      class NetIMAPAdapter
        attr_reader :imap, :selected

        def initialize(imap)
          @imap = imap
          @selected = nil
        end

        def select(mailbox)
          @imap.select(mailbox)
          @selected = mailbox
        end

        def examine(mailbox)
          @imap.examine(mailbox)
          @selected = mailbox
        end

        def fetch(set, attributes = DEFAULT_FETCH_ATTRIBUTES)
          @imap.fetch(set, attributes)
        end

        def search(criteria)
          @imap.search(criteria)
        end

        def status(mailbox, attribute)
          @imap.status(mailbox, attribute)
        end
      end

      # In-memory scripted IMAP-like connection for deterministic verification
      # and offline recovery runs.  Mailbox state is a hash of mailbox name to
      # `{ messages: [ScriptedMessage, ...] }`; messages carry their true
      # sequence number, UID and bytes.  `request_log` records every command so
      # tests can prove archived numbers were never requested again.
      class ScriptedConnection
        ScriptedMessage = Struct.new(:seqno, :uid, :subject, :body, keyword_init: true) do
          def sha256 = RangeSupport.sha256_hex(body.to_s)
          def size = body.to_s.bytesize
        end

        ScriptedFetch = Struct.new(:seqno, :attr, keyword_init: true)

        attr_reader :request_log, :selected, :mailboxes

        def initialize(mailboxes = {})
          @mailboxes = mailboxes
          @selected = nil
          @request_log = []
          @tag_counter = 0
          @fetch_hook = nil
        end

        def on_fetch(&block)
          @fetch_hook = block
        end

        def select(mailbox)
          raise RecoveryError, "unknown mailbox #{mailbox.inspect}" unless @mailboxes.key?(mailbox)
          @selected = mailbox
          @request_log << { phase: :select, command: "SELECT", mailbox: mailbox, set: nil }
          mailbox_state(mailbox).fetch(:messages, []).size
        end

        def status(mailbox, attribute)
          count = mailbox_state(mailbox).fetch(:messages, []).size
          { attribute.to_s => count }
        end

        def search(criteria)
          messages = mailbox_state(@selected).fetch(:messages, [])
          messages.map(&:seqno)
        end

        def fetch(set, attributes = DEFAULT_FETCH_ATTRIBUTES)
          numbers = RangeSupport.sequence_set(set).numbers
          @tag_counter += 1
          tag = "SCRIPT#{format("%04d", @tag_counter)}"
          @request_log << {
            phase: :fetch, command: "FETCH", tag: tag, mailbox: @selected,
            set: RangeSupport.sequence_set_string(set), requested_numbers: numbers,
            attributes: attributes
          }
          @fetch_hook&.call(self, set, numbers)

          messages = mailbox_state(@selected).fetch(:messages, [])
          by_seqno = messages.to_h { |message| [message.seqno, message] }
          numbers.filter_map { |number| by_seqno[number] }.map do |message|
            ScriptedFetch.new(
              seqno: message.seqno,
              attr: {
                "UID" => message.uid,
                "RFC822.SIZE" => message.size,
                "SUBJECT" => message.subject,
                "BODY[]" => message.body,
                "BODY.PEEK[]" => message.body
              }
            )
          end
        end

        def fetch_sets_for(mailbox)
          @request_log.select { |entry| entry[:phase] == :fetch && entry[:mailbox] == mailbox }
                      .map { |entry| entry[:set] }
        end

        def selected_mailbox_sequence
          @selected
        end

        private

        def mailbox_state(mailbox)
          @mailboxes[mailbox] ||= {}
        end
      end

      # Convenience facade for the common audit -> plan -> recover flow.
      class Collector
        def initialize(trace, archive: ArchiveStore.new, connection: nil)
          @trace = trace
          @archive = archive
          @connection = connection
        end

        def audit
          Auditor.new(@trace, archive: @archive).audit
        end

        def plan(audit_result = nil)
          audit_result ||= audit
          RecoveryPlanner.new(audit_result, archive: @archive).plan
        end

        def recover(audit_result = nil, plan_result = nil, connection: @connection)
          audit_result ||= audit
          plan_result ||= plan(audit_result)
          raise RecoveryError, "a connection is required to run recovery" unless connection
          RecoveryRunner.new(connection, archive: @archive).run(plan_result)
        end
      end

      def self.audit(trace, archive: ArchiveStore.new)
        Auditor.new(trace, archive: archive).audit
      end

      def self.plan(audit, archive:)
        RecoveryPlanner.new(audit, archive: archive).plan
      end

      def self.recover(plan, connection, archive:)
        RecoveryRunner.new(connection, archive: archive).run(plan)
      end
    end
  end
end
