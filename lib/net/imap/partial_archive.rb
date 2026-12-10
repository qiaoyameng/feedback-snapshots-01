# frozen_string_literal: true

require "json"
require "fileutils"
require "time"

module Net
  class IMAP
    # = PartialArchive
    #
    # Reassembles body parts that are delivered by IMAP as multiple partial
    # <tt>BODY[section]<offset></tt> responses, and archives the resulting
    # attachments together with their exact IMAP identities.
    #
    # A single archive can contain several attachments that share the same
    # file name but belong to different messages (for example the original
    # message and a forwarded copy).  Each {Identity} records the real mailbox
    # label, the message sequence number and UID, the MIME section path and
    # the file name, so same-named parts are never conflated.
    #
    # {PartAssembly} keeps sparse, offset-addressed storage:
    #
    # * overlapping deliveries with identical bytes are valid retransmissions
    #   and never increase the unique body storage;
    # * overlapping deliveries with different bytes are recorded as
    #   {Conflict} ranges and the part is held for review instead of being
    #   silently overwritten;
    # * uncovered spans are reported by {PartAssembly#missing_spans} so only
    #   the precise gaps need to be re-fetched.
    #
    # {Session} scopes deliveries to one connected round selected on one
    # mailbox.  A packet that arrives after a disconnect, or after the mailbox
    # label has changed, is appended to {Session#history} and is never merged
    # into the current round.
    #
    # {Archiver} materializes deliverable parts as files and writes a JSON
    # manifest; conflicted parts are staged under +review/+ with their conflict
    # ranges while unaffected parts (including independently confirmed empty
    # parts) are still delivered.
    #
    # The deterministic end-to-end scenario from the task description is
    # implemented by {QuoteArchiveScenario} and exercised by
    # <tt>bin/quote_archive</tt> and <tt>test/partial_archive_self_check.rb</tt>.
    module PartialArchive
      # Raised when a part cannot be materialized because ranges are missing.
      class IncompletePartError < StandardError; end

      # Raised when a clean body is requested from a part with conflicts.
      class ConflictError < StandardError; end

      # A half-open byte span <tt>[begin, end)</tt>, addressed by absolute
      # octet offset within a part's transfer representation.
      class Span
        attr_reader :begin_offset, :end_offset

        def initialize(begin_offset, end_offset)
          first = Integer(begin_offset)
          last = Integer(end_offset)
          raise ArgumentError, "span begin must be >= 0: #{first}" if first.negative?
          raise ArgumentError, "span end must be >= begin: #{first}..#{last}" if last < first
          @begin_offset = first
          @end_offset = last
        end

        def length = end_offset - begin_offset

        def include?(offset)
          begin_offset <= offset && offset < end_offset
        end

        def overlap?(other)
          begin_offset < other.end_offset && other.begin_offset < end_offset
        end

        # Returns the intersection with +other+, or +nil+ when disjoint.
        def intersection(other)
          first = [begin_offset, other.begin_offset].max
          last  = [end_offset, other.end_offset].min
          Span.new(first, last) if first < last
        end

        # Returns the spans of +self+ not covered by any of +others+.
        def subtract(others)
          return [] if length.zero?
          pieces = [self]
          Array(others).each do |other|
            next if other.length.zero? || !overlap?(other)
            cut = intersection(other)
            pieces = pieces.flat_map do |piece|
              if piece.begin_offset >= cut.end_offset || piece.end_offset <= cut.begin_offset
                [piece]
              else
                result = []
                result << Span.new(piece.begin_offset, cut.begin_offset) if piece.begin_offset < cut.begin_offset
                result << Span.new(cut.end_offset, piece.end_offset)   if cut.end_offset < piece.end_offset
                result
              end
            end
          end
          pieces.reject { |piece| piece.length.zero? }
        end

        # Merges overlapping (and optionally adjacent) spans, sorted.
        def self.union(spans, adjacent: true)
          sorted = Array(spans).reject { |span| span.length.zero? }
                               .map { |span| Span.new(span.begin_offset, span.end_offset) }
                               .sort_by(&:begin_offset)
          merged = []
          sorted.each do |span|
            if merged.empty? || span.begin_offset > merged.last.end_offset ||
               (!adjacent && span.begin_offset == merged.last.end_offset)
              merged << span
            else
              merged[-1] = Span.new(merged.last.begin_offset,
                                    [merged.last.end_offset, span.end_offset].max)
            end
          end
          merged
        end

        def to_range = (begin_offset...end_offset)

        def to_a = [begin_offset, end_offset]

        def to_h = { begin: begin_offset, end: end_offset, length: length }

        def ==(other)
          other.is_a?(Span) &&
            other.begin_offset == begin_offset && other.end_offset == end_offset
        end
        alias eql? ==

        def hash = [begin_offset, end_offset].hash

        def inspect = "#<#{self.class} #{begin_offset}...#{end_offset}>"
      end

      # The stable identity of one MIME part inside one mailbox message.
      class Identity
        attr_reader :mailbox, :uidvalidity, :uid, :sequence, :section, :filename

        def initialize(mailbox:, uid: nil, sequence: nil, section: [],
                       filename: nil, uidvalidity: nil)
          raise ArgumentError, "mailbox is required" if mailbox.nil? || mailbox.to_s.empty?
          @mailbox = mailbox.to_s
          @uidvalidity = coerce_optional_integer(uidvalidity, "uidvalidity")
          @uid = coerce_optional_integer(uid, "uid")
          @sequence = coerce_optional_integer(sequence, "sequence")
          @section = Array(section).flatten.compact.map { |part| Integer(part) }
          @filename = filename.to_s unless filename.nil? || filename.to_s.empty?
          @filename ||= nil
        end

        # Stable registry key: mailbox + immutable UID (or sequence) + section.
        def key
          message_id = uid || sequence
          [mailbox, uidvalidity, message_id, section.join(".")]
        end

        def part_attr = section.empty? ? "BODY[]" : "BODY[#{section.join(".")}]"

        def display_name
          message_id = uid || sequence || "?"
          section_label = section.empty? ? "body" : section.join("_")
          "#{mailbox}##{message_id}/#{section_label}"
        end

        def slug
          mailbox_slug = mailbox.gsub(/[^A-Za-z0-9._-]+/, "_")
          message_id = uid || sequence || "unknown"
          section_slug = section.empty? ? "body" : section.join("_")
          [mailbox_slug, "uid#{message_id}", "part#{section_slug}"].join("--")
        end

        def to_h
          {
            mailbox: mailbox,
            uidvalidity: uidvalidity,
            uid: uid,
            sequence: sequence,
            section: section,
            filename: filename,
          }
        end

        def ==(other)
          other.is_a?(Identity) && key == other.key
        end
        alias eql? ==

        def hash = key.hash

        private

        def coerce_optional_integer(value, name)
          return nil if value.nil?
          Integer(value)
        rescue ArgumentError, TypeError
          raise ArgumentError, "#{name} must be an integer: #{value.inspect}"
        end
      end

      # A single partial body delivery: binary +data+ begins at absolute
      # octet +offset+ of the part's transfer representation.
      class Chunk
        attr_reader :identity, :offset, :data, :source, :round, :received_at

        def initialize(identity:, offset:, data:, source: nil, round: nil,
                       received_at: Time.now.utc)
          identity = Identity.new(**identity) if identity.is_a?(Hash)
          raise ArgumentError, "identity is required" unless identity.is_a?(Identity)
          @identity = identity
          @offset = Integer(offset)
          raise ArgumentError, "offset must be >= 0" if @offset.negative?
          @data = String(data).b
          @source = source
          @round = round
          @received_at = received_at
        end

        def span = Span.new(offset, offset + data.bytesize)

        def bytesize = data.bytesize

        def to_h
          {
            identity: identity.to_h,
            offset: offset,
            length: bytesize,
            source: source,
            round: round,
            received_at: received_at.utc.iso8601,
          }
        end
      end
      Packet = Chunk

      # Records a disagreement between overlapping deliveries.
      class Conflict
        attr_reader :span, :existing, :incoming, :differences, :source

        def initialize(span:, existing:, incoming:, differences: [], source: nil)
          @span = span
          @existing = String(existing).b
          @incoming = String(incoming).b
          @differences = differences.map do |offset, old_byte, new_byte|
            { offset: Integer(offset), existing: Integer(old_byte), incoming: Integer(new_byte) }
          end
          @source = source
        end

        # Contiguous offset runs that differ, as half-open spans.
        def difference_spans
          offsets = differences.map { |entry| entry[:offset] }.sort
          runs = []
          offsets.each do |offset|
            if runs.empty? || offset > runs.last.end_offset
              runs << Span.new(offset, offset + 1)
            else
              runs[-1] = Span.new(runs.last.begin_offset, offset + 1)
            end
          end
          runs
        end

        def to_h
          {
            range: span.to_a,
            begin: span.begin_offset,
            end: span.end_offset,
            length: span.length,
            difference_ranges: difference_spans.map(&:to_a),
            differences: differences.map do |entry|
              {
                offset: entry[:offset],
                existing_byte: entry[:existing],
                incoming_byte: entry[:incoming],
                existing_hex: format("%02x", entry[:existing]),
                incoming_hex: format("%02x", entry[:incoming]),
              }
            end,
            source: source,
          }
        end
      end

      # Outcome of feeding one chunk to a {PartAssembly}.
      class IngestResult
        attr_reader :action, :added_spans, :retransmitted_spans,
                    :dedup_bytes, :conflicts, :chunk

        def initialize(action:, chunk:, added_spans: [], retransmitted_spans: [],
                       dedup_bytes: 0, conflicts: [])
          @action = action
          @chunk = chunk
          @added_spans = added_spans
          @retransmitted_spans = retransmitted_spans
          @dedup_bytes = dedup_bytes
          @conflicts = conflicts
        end

        def retransmitted? = action == :retransmitted
        def conflict? = action == :conflict || !conflicts.empty?
      end

      # Reassembles one {Identity}'s offset-addressed transfer bytes.
      #
      # Storage is a sorted list of disjoint segments.  Bytes already stored
      # identically on an overlap are never inserted again, so valid
      # retransmissions leave {storage_bytes} unchanged.  Conflicting overlap
      # bytes keep the first writer's value and produce {Conflict} records.
      class PartAssembly
        attr_reader :identity, :encoding, :expected_size, :segments,
                    :conflicts, :chunks_received, :retransmissions,
                    :dedup_bytes, :size_confirmed_at

        def initialize(identity = nil, expected_size: nil, encoding: nil, **identity_keywords)
          identity = identity_keywords if identity.nil? && !identity_keywords.empty?
          identity = Identity.new(**identity) if identity.is_a?(Hash)
          raise ArgumentError, "identity is required" unless identity.is_a?(Identity)
          @identity = identity
          @encoding = encoding.to_s unless encoding.nil?
          @expected_size = coerce_size(expected_size)
          @size_confirmed = !expected_size.nil?
          @segments = []
          @conflicts = []
          @chunks_received = 0
          @retransmissions = 0
          @dedup_bytes = 0
          @size_confirmed_at = nil
        end

        # Declares the authoritative total transfer size (e.g. from
        # BODYSTRUCTURE) and marks it as independently confirmed.
        def confirm_size(size, source: nil)
          @expected_size = coerce_size(size)
          @size_confirmed = true
          @size_confirmed_at = source
          self
        end

        def size_confirmed? = @size_confirmed

        # Feeds a {Chunk}, or raw +offset+/+data+.
        def add(chunk_or_offset, data = nil, source: nil)
          chunk =
            case chunk_or_offset
            when Chunk then chunk_or_offset
            else Chunk.new(identity: identity, offset: chunk_or_offset, data: data, source: source)
            end
          ingest(chunk)
        end
        alias << add

        def covered_spans
          Span.union(segments.map(&:span), adjacent: false)
        end

        # Unique bytes currently stored (sum of segment lengths).  A valid
        # retransmission does not increase this.
        def storage_bytes
          segments.sum { |segment| segment.span.length }
        end
        alias bytes_stored storage_bytes

        # Spans still missing within the confirmed expected size.  Without a
        # confirmed size, the gaps between received spans are reported too.
        def missing_spans
          known_end = expected_size || segments.map { |segment| segment.span.end_offset }.max || 0
          covered = covered_spans
          Span.new(0, known_end).subtract(covered)
        end

        def missing_ranges = missing_spans.map(&:to_a)

        def conflict_ranges = conflicts.flat_map { |conflict| conflict.difference_spans.map(&:to_a) }

        def conflicted? = !conflicts.empty?

        def complete?
          return false if expected_size.nil?
          missing_spans.empty? && storage_bytes == expected_size
        end

        # True when the zero-byte nature of the part was confirmed.
        def empty?
          expected_size == 0 && size_confirmed? && complete? && !conflicted?
        end

        def ready?
          complete? && !conflicted? && size_confirmed?
        end

        # :empty, :complete, :conflict or :incomplete.
        def status
          return :conflict if conflicted?
          return :empty if expected_size == 0 && size_confirmed?
          complete? ? :complete : :incomplete
        end

        # Materializes the first-writer transfer bytes in offset order.
        # Raises {IncompletePartError} when ranges are missing.
        def data
          unless complete?
            raise IncompletePartError,
                  "#{identity.display_name} is incomplete; missing ranges: #{missing_ranges.inspect}"
          end
          segments.sort_by { |segment| segment.span.begin_offset }.map(&:data).join
        end
        alias assembled data
        alias body data
        alias to_s data

        # Best-effort concatenation of whatever has been stored (used to stage
        # a conflict candidate for review).
        def candidate_data
          segments.sort_by { |segment| segment.span.begin_offset }.map(&:data).join
        end

        # Decodes the assembled transfer representation into the archived
        # attachment bytes using the part's transfer encoding.
        def decoded_data
          transfer = data
          decode_transfer(transfer, encoding)
        end

        # Precise re-fetch requests for every missing span, using the same
        # <tt>BODY[section]<offset></tt> partial attribute convention as
        # Net::IMAP::FetchData#part(offset:).
        def refetch_requests
          missing_spans.map do |span|
            RefetchRequest.new(
              identity: identity,
              offset: span.begin_offset,
              length: span.length,
              attr: "#{identity.part_attr}<#{span.begin_offset}>",
            )
          end
        end

        def to_h
          {
            identity: identity.to_h,
            encoding: encoding,
            expected_size: expected_size,
            size_confirmed: size_confirmed?,
            status: status,
            complete: complete?,
            empty: empty?,
            conflicted: conflicted?,
            storage_bytes: storage_bytes,
            chunks_received: chunks_received,
            retransmissions: retransmissions,
            dedup_bytes: dedup_bytes,
            covered_ranges: covered_spans.map(&:to_a),
            missing_ranges: missing_ranges,
            conflict_ranges: conflict_ranges,
            conflicts: conflicts.map(&:to_h),
            refetch_requests: refetch_requests.map(&:to_h),
          }
        end

        private

        Segment = Struct.new(:span, :data)

        def ingest(chunk)
          @chunks_received += 1
          chunk_span = chunk.span
          new_conflicts = []
          retransmitted_spans = []
          dedup = 0

          segments.each do |segment|
            overlap = chunk_span.intersection(segment.span)
            next unless overlap

            chunk_slice = chunk.data.byteslice(overlap.begin_offset - chunk_span.begin_offset,
                                               overlap.length)
            stored_slice = segment.data.byteslice(overlap.begin_offset - segment.span.begin_offset,
                                                 overlap.length)
            if chunk_slice == stored_slice
              dedup += overlap.length
              retransmitted_spans << overlap
            else
              differences = []
              overlap.length.times do |index|
                offset = overlap.begin_offset + index
                old_byte = stored_slice.getbyte(index)
                new_byte = chunk_slice.getbyte(index)
                differences << [offset, old_byte, new_byte] if old_byte != new_byte
              end
              new_conflicts << Conflict.new(
                span: overlap,
                existing: stored_slice,
                incoming: chunk_slice,
                differences: differences,
                source: chunk.source,
              )
            end
          end

          @dedup_bytes += dedup
          @conflicts.concat(new_conflicts)

          uncovered = chunk_span.subtract(covered_spans)
          added_spans = []
          uncovered.each do |span|
            next if span.length.zero?
            bytes = chunk.data.byteslice(span.begin_offset - chunk_span.begin_offset, span.length)
            @segments << Segment.new(span, bytes)
            added_spans << span
          end
          merge_segments!

          if added_spans.empty? && new_conflicts.empty? && !retransmitted_spans.empty?
            @retransmissions += 1
            action = :retransmitted
          elsif new_conflicts.any?
            action = :conflict
          else
            action = :stored
          end

          IngestResult.new(
            action: action,
            chunk: chunk,
            added_spans: added_spans,
            retransmitted_spans: Span.union(retransmitted_spans, adjacent: false),
            dedup_bytes: dedup,
            conflicts: new_conflicts,
          )
        end

        def merge_segments!
          sorted = @segments.sort_by { |segment| segment.span.begin_offset }
          merged = []
          sorted.each do |segment|
            if merged.empty? || segment.span.begin_offset > merged.last.span.end_offset
              merged << segment
            elsif segment.span.begin_offset == merged.last.span.end_offset
              previous = merged.last
              merged[-1] = Segment.new(
                Span.new(previous.span.begin_offset, segment.span.end_offset),
                previous.data + segment.data,
              )
            else
              # Overlapping segments only exist around conflicting first-writer
              # regions; keep the earlier (first writer) segment untouched.
              merged << segment
            end
          end
          @segments = merged
        end

        def coerce_size(size)
          return nil if size.nil?
          value = Integer(size)
          raise ArgumentError, "expected size must be >= 0" if value.negative?
          value
        end

        def decode_transfer(transfer, encoding)
          case encoding.to_s.downcase
          when "", "binary", "8bit", "7bit", "identity", "nil"
            transfer.dup
          when "base64", "b64"
            transfer.unpack1("m")
          when "quoted-printable", "qp"
            require "quoted_printable" rescue nil
            if defined?(QuotedPrintable)
              QuotedPrintable.decode(transfer)
            else
              decode_quoted_printable(transfer)
            end
          else
            transfer.dup
          end
        end

        def decode_quoted_printable(transfer)
          transfer.b.gsub(/=\r?\n/, "").gsub(/=([0-9A-Fa-f]{2})/) { [$1.hex].pack("C") }
        end
      end
      Assembly = PartAssembly
      Assembler = PartAssembly
      Buffer = PartAssembly

      # A precise re-fetch instruction for one missing span.
      class RefetchRequest
        attr_reader :identity, :offset, :length, :attr

        def initialize(identity:, offset:, length:, attr:)
          @identity = identity
          @offset = offset
          @length = length
          @attr = attr
        end

        def to_h
          {
            mailbox: identity.mailbox,
            uid: identity.uid,
            sequence: identity.sequence,
            section: identity.section,
            offset: offset,
            length: length,
            attr: attr,
          }
        end
      end

      # A packet that was rejected because it belonged to a closed round or a
      # mailbox label that no longer matches the current round.
      class LateDelivery
        attr_reader :chunk, :reason, :recorded_at

        REASONS = %i[disconnected mailbox_label_changed stale_round unknown_round].freeze

        def initialize(chunk, reason:, recorded_at: Time.now.utc)
          reason = reason.to_sym
          raise ArgumentError, "unknown late-delivery reason: #{reason}" unless REASONS.include?(reason)
          @chunk = chunk
          @reason = reason
          @recorded_at = recorded_at
        end

        def to_h
          {
            kind: "late_delivery",
            reason: reason,
            recorded_at: recorded_at.utc.iso8601,
            chunk: chunk.to_h,
          }
        end
      end

      # One connected ingestion round scoped to one real mailbox label.
      class Round
        attr_reader :id, :mailbox, :uidvalidity, :started_at, :closed_at, :parts

        def initialize(id:, mailbox:, uidvalidity: nil, started_at: Time.now.utc)
          @id = id
          @mailbox = mailbox.to_s
          @uidvalidity = uidvalidity
          @started_at = started_at
          @closed_at = nil
          @parts = {}
        end

        def closed? = !@closed_at.nil?
        def connected? = !closed?

        def close!(at: Time.now.utc)
          @closed_at = at
          self
        end

        def part(identity, **options)
          @parts[identity.key] ||= PartAssembly.new(identity, **options)
        end

        def part_for(identity) = @parts[identity.key]

        def to_h
          {
            id: id,
            mailbox: mailbox,
            uidvalidity: uidvalidity,
            started_at: started_at.utc.iso8601,
            closed_at: closed_at&.utc&.iso8601,
            parts: parts.values.map(&:to_h),
          }
        end
      end

      # Scopes chunk ingestion to the current connected round and mailbox.
      # Stale or mismatched packets are diverted to {#history}.
      class Session
        attr_reader :rounds, :history, :current_round, :round_counter

        def initialize(mailbox: "INBOX", uidvalidity: nil)
          @rounds = []
          @history = []
          @round_counter = 0
          @current_round = open_round(mailbox: mailbox, uidvalidity: uidvalidity)
        end

        # Opens a new round (for example after reconnect or selecting another
        # mailbox).  The previous round is closed.
        def open_round(mailbox:, uidvalidity: nil)
          current_round&.close!
          @round_counter += 1
          @current_round = Round.new(id: @round_counter, mailbox: mailbox, uidvalidity: uidvalidity)
          @rounds << @current_round
          @current_round
        end

        # Marks the connection down.  The current round stops accepting
        # continuations.
        def disconnect!
          current_round&.close!
          current_round
        end

        def connected? = current_round&.connected? || false

        def mailbox = current_round&.mailbox

        # Registers (or returns) the assembler for +identity+ in the current round.
        def part(identity, **options)
          current_round.part(identity, **options)
        end

        # Feeds a {Chunk} (or keyword arguments).  Accepted chunks return an
        # {IngestResult}; rejected late packets are recorded in {#history} and
        # return the {LateDelivery}.
        def receive(chunk)
          chunk = coerce_chunk(chunk)
          rejection = reject_reason(chunk)
          if rejection
            late = LateDelivery.new(chunk, reason: rejection)
            @history << late
            return late
          end

          part = current_round.part(chunk.identity)
          part.add(chunk)
        end
        alias << receive
        alias ingest receive

        # Adapts a parsed Net::IMAP::FetchData response into a chunk.
        def ingest_fetch(fetch_data, mailbox: nil, filename: nil, encoding: nil, uidvalidity: nil)
          chunk = FetchAdapter.chunk_from_fetch(fetch_data,
                                                 mailbox: mailbox || self.mailbox,
                                                 filename: filename,
                                                 encoding: encoding,
                                                 uidvalidity: uidvalidity)
          receive(chunk)
        end

        def all_refetch_requests
          current_round.parts.values.flat_map(&:refetch_requests)
        end

        def history_records = history.map(&:to_h)

        private

        def coerce_chunk(chunk)
          return chunk if chunk.is_a?(Chunk)
          raise ArgumentError, "expected a PartialArchive::Chunk"
        end

        def reject_reason(chunk)
          round = current_round
          if round.nil? || round.closed?
            :disconnected
          elsif chunk.identity.mailbox != round.mailbox
            :mailbox_label_changed
          elsif chunk.identity.uidvalidity && round.uidvalidity &&
                chunk.identity.uidvalidity != round.uidvalidity
            :mailbox_label_changed
          elsif chunk.round && chunk.round.to_s != round.id.to_s
            :stale_round
          end
        end
      end

      # Converts parsed +Net::IMAP::FetchData+ responses into {Chunk} objects,
      # recovering the real section path and absolute partial offset from the
      # response attribute label (e.g. <tt>BODY[1.2]<4></tt>).
      module FetchAdapter
        ATTR_PATTERN = /\ABODY(?:\.PEEK)?\[([^\]]*)\](?:<([^>]+)>)?\z/i
        module_function

        def parse_attr_key(key)
          match = ATTR_PATTERN.match(key.to_s)
          return nil unless match
          section = parse_section(match[1].to_s)
          partial = match[2].to_s
          offset = partial.empty? ? 0 : partial.split(".").first.to_i
          { section: section, offset: offset, partial: partial }
        end

        def parse_section(spec)
          spec.split(".")
              .reject { |token| token =~ /\A(?:HEADER(?:\.FIELDS.*)?|TEXT|MIME)\z/i }
              .map { |token| Integer(token) }
        end

        def chunk_from_fetch(response, mailbox:, filename: nil, encoding: nil, uidvalidity: nil)
          fetch_data = response.respond_to?(:attr) ? response : response.data
          key, value = fetch_data.attr.find { |attr_key, _| ATTR_PATTERN.match?(attr_key.to_s) }
          raise ArgumentError, "FetchData has no BODY[section] attribute: #{fetch_data.attr.keys.inspect}" if key.nil?
          parsed = parse_attr_key(key)
          uid = fetch_data.attr["UID"] || (fetch_data.respond_to?(:uid) ? fetch_data.uid : nil)
          identity = Identity.new(
            mailbox: mailbox,
            uid: uid,
            sequence: fetch_data.seqno,
            section: parsed[:section],
            filename: filename,
            uidvalidity: uidvalidity,
          )
          Chunk.new(identity: identity, offset: parsed[:offset], data: value,
                    source: "FETCH #{key}")
        end
      end

      # Writes a session's parts to an archive directory and a JSON manifest.
      class Archiver
        MANIFEST_NAME = "manifest.json"
        HISTORY_DIR = "history"

        attr_reader :root

        def initialize(root)
          @root = File.expand_path(root)
          FileUtils.mkdir_p(@root)
        end

        # Exports +session+ under <tt>root/<run_name>/</tt>.  +encodings+ maps
        # an {Identity#key} (or identity itself) to a transfer encoding.
        def export(session, run_name, encodings: {})
          run_dir = File.join(@root, sanitize_name(run_name))
          files_dir = File.join(run_dir, "files")
          review_dir = File.join(run_dir, "review")
          FileUtils.mkdir_p(files_dir)
          FileUtils.mkdir_p(review_dir)

          entries = session.current_round.parts.values.map do |part|
            apply_encoding(part, encodings)
            write_part(run_dir, files_dir, review_dir, part)
          end

          manifest = {
            format: "gsb-partial-archive-manifest",
            format_version: 1,
            run: run_name,
            generated_at: Time.now.utc.iso8601,
            round: session.current_round.to_h,
            parts: entries,
            history: session.history_records,
          }
          manifest_path = File.join(run_dir, MANIFEST_NAME)
          File.binwrite(manifest_path, JSON.pretty_generate(manifest) + "\n")

          append_history(session.history)

          Report.new(run_dir: run_dir, manifest_path: manifest_path, manifest: manifest,
                     entries: entries, history: session.history)
        end

        private

        def apply_encoding(part, encodings)
          encoding = encodings[part.identity.key] || encodings[part.identity]
          part.instance_variable_set(:@encoding, encoding.to_s) if encoding
        end

        def write_part(run_dir, files_dir, review_dir, part)
          identity = part.identity
          base_name = safe_filename(identity.filename)
          slug = identity.slug
          entry = {
            identity: identity.to_h,
            status: part.status,
            deliverable: false,
            encoding: part.encoding,
            storage_bytes: part.storage_bytes,
            decoded_bytes: nil,
            path: nil,
            review_path: nil,
            covered_ranges: part.covered_spans.map(&:to_a),
            missing_ranges: part.missing_ranges,
            conflict_ranges: part.conflict_ranges,
            retransmissions: part.retransmissions,
            dedup_bytes: part.dedup_bytes,
            conflicts: part.conflicts.map(&:to_h),
            refetch_requests: part.refetch_requests.map(&:to_h),
          }

          case part.status
          when :complete, :empty
            relative_dir = File.join("files", slug)
            absolute_dir = File.join(files_dir, slug)
            FileUtils.mkdir_p(absolute_dir)
            relative_path = File.join(relative_dir, base_name)
            absolute_path = File.join(absolute_dir, base_name)
            bytes = part.decoded_data
            File.binwrite(absolute_path, bytes)
            entry[:deliverable] = true
            entry[:path] = relative_path
            entry[:decoded_bytes] = bytes.bytesize
          when :conflict
            review_identity_dir = File.join(review_dir, slug)
            FileUtils.mkdir_p(review_identity_dir)
            candidate_relative = File.join("review", slug, "#{base_name}.candidate")
            candidate_absolute = File.join(review_dir, slug, "#{base_name}.candidate")
            candidate = begin
              part.decoded_data
            rescue IncompletePartError, ConflictError
              part.candidate_data
            end
            File.binwrite(candidate_absolute, candidate)
            conflict_report = File.join(review_dir, slug, "conflicts.json")
            File.binwrite(conflict_report,
                          JSON.pretty_generate(identity: identity.to_h,
                                               conflict_ranges: part.conflict_ranges,
                                               conflicts: part.conflicts.map(&:to_h)) + "\n")
            entry[:review_path] = candidate_relative
            entry[:conflict_report_path] = File.join("review", slug, "conflicts.json")
            entry[:candidate_bytes] = candidate.bytesize
          else
            entry[:note] = "missing ranges must be re-fetched before delivery"
          end

          entry
        end

        def append_history(history)
          return if history.empty?
          history_dir = File.join(@root, HISTORY_DIR)
          FileUtils.mkdir_p(history_dir)
          path = File.join(history_dir, "late-deliveries.jsonl")
          File.open(path, "ab") do |io|
            history.each { |record| io.write(JSON.generate(record.to_h) + "\n") }
          end
        end

        def safe_filename(filename)
          base = File.basename(filename.to_s)
          base = base.gsub(/[\/\0]/, "_") unless filename.nil?
          base = "part.bin" if base.empty? || base == "." || base == ".."
          base
        end

        def sanitize_name(name)
          name.to_s.gsub(/[^A-Za-z0-9._-]+/, "_").gsub(/\A_+|_+\z/, "")
                   .then { |slug| slug.empty? ? "run" : slug }
        end
      end

      # Result of an {Archiver#export}.
      Report = Struct.new(:run_dir, :manifest_path, :manifest, :entries, :history,
                           keyword_init: true) do
        def delivered_entries = entries.select { |entry| entry[:deliverable] }
        def conflict_entries  = entries.select { |entry| entry[:status] == :conflict }
        def incomplete_entries = entries.select { |entry| entry[:status] == :incomplete }
      end

      # Drives a live Net::IMAP connection through precise gap re-fetches.
      class Fetcher
        attr_reader :imap, :mailbox

        def initialize(imap, mailbox:)
          @imap = imap
          @mailbox = mailbox
        end

        # Fetches +identity+'s part until its ranges are complete or no
        # progress is made.  Returns the assembled {PartAssembly} in a fresh
        # {Session}.
        def assemble(identity, expected_size:, encoding: nil, max_rounds: 16)
          session = Session.new(mailbox: mailbox)
          part = session.part(identity, expected_size: expected_size, encoding: encoding)
          rounds = 0
          while !part.complete? && rounds < max_rounds
            requests = part.refetch_requests
            break if requests.empty?
            rounds += 1
            before = part.storage_bytes
            requests.each do |request|
              responses = fetch_request(identity, request.attr)
              responses.each { |fetch_data| session.ingest_fetch(fetch_data, encoding: encoding) }
            end
            break if part.storage_bytes == before && !part.conflicted?
          end
          part
        end

        private

        def fetch_request(identity, attr)
          if identity.uid
            imap.uid_fetch(identity.uid, [attr]) || []
          else
            imap.fetch(identity.sequence, [attr]) || []
          end
        end
      end

      # One part discovered from a parsed +BODYSTRUCTURE+ response, carrying
      # the real section path and metadata needed to build an {Identity}.
      PartDescriptor = Struct.new(:identity, :section, :filename, :size,
                                  :encoding, :media_type, :subtype,
                                  :attachment, keyword_init: true)

      # Walks parsed +Net::IMAP::BodyStructure+ trees and turns every MIME
      # part into a {PartDescriptor} with its IMAP section path.  This is how
      # an archiver discovers the real mailbox/message/part identities (and
      # confirmed sizes, including zero-byte parts) instead of assuming them.
      module PartCatalog
        module_function

        # Returns descriptors for all parts in +bodystructure+.  +mailbox+,
        # +uid+ and +sequence+ identify the owning message.
        def describe(bodystructure, mailbox:, uid: nil, sequence: nil, uidvalidity: nil)
          descriptors = []
          walk(bodystructure, [], mailbox, uid, sequence, uidvalidity, descriptors)
          descriptors
        end

        # Only attachment descriptors (a filename or an attachment
        # disposition), in section order.
        def attachments(bodystructure, **identity_options)
          describe(bodystructure, **identity_options).select(&:attachment)
        end

        def walk(node, prefix, mailbox, uid, sequence, uidvalidity, out)
          case node
          when Net::IMAP::BodyTypeMultipart
            node.parts.each_with_index do |child, index|
              walk(child, prefix + [index + 1], mailbox, uid, sequence, uidvalidity, out)
            end
          when Net::IMAP::BodyTypeMessage
            emit(node, prefix, mailbox, uid, sequence, uidvalidity, out)
            walk(node.body, prefix, mailbox, uid, sequence, uidvalidity, out) if node.body
          else
            emit(node, prefix, mailbox, uid, sequence, uidvalidity, out)
          end
        end

        def emit(node, section, mailbox, uid, sequence, uidvalidity, out)
          filename = filename_of(node)
          disposition = node.respond_to?(:disposition) ? node.disposition : nil
          dsp_type = disposition&.dsp_type
          attachment = dsp_type.to_s.downcase == "attachment" || !filename.nil?
          identity = Identity.new(
            mailbox: mailbox, uid: uid, sequence: sequence,
            section: section, filename: filename, uidvalidity: uidvalidity,
          )
          out << PartDescriptor.new(
            identity: identity,
            section: section,
            filename: filename,
            size: node.respond_to?(:size) ? node.size : nil,
            encoding: node.respond_to?(:encoding) && node.encoding ? node.encoding.to_s.downcase : nil,
            media_type: node.media_type.to_s,
            subtype: node.subtype.to_s,
            attachment: attachment,
          )
        end

        def filename_of(node)
          disposition = node.respond_to?(:disposition) ? node.disposition : nil
          name = param_value(disposition&.param, "filename", "name")
          return name unless name.nil? || name.to_s.empty?
          name = param_value(node.respond_to?(:param) ? node.param : nil, "name", "filename")
          name.nil? || name.to_s.empty? ? nil : name.to_s
        end

        def param_value(param, *keys)
          return nil unless param.is_a?(Hash)
          keys.each do |key|
            param.each do |present_key, value|
              return value if present_key.to_s.downcase == key.downcase && !value.nil?
            end
          end
          nil
        end
      end
    end
  end

  # Common naming aliases for the reassembler and archive writer.
  class IMAP
    PartialFetchAssembler = PartialArchive::PartAssembly
    PartialRangeAssembler = PartialArchive::PartAssembly
    PartialArchiveAssembler = PartialArchive::PartAssembly
    PartialReassembler = PartialArchive::PartAssembly
    RangeReassembler = PartialArchive::PartAssembly
    QuoteArchive = PartialArchive::Archiver
    QuoteArchiver = PartialArchive::Archiver
    PartCatalog = PartialArchive::PartCatalog
  end
end

# Convenience top-level alias for standalone consumers that load
# <tt>partial_archive</tt> directly.
PartialArchive = Net::IMAP::PartialArchive unless defined?(PartialArchive)
