# frozen_string_literal: true
#
# = net/imap/archive.rb
#
# An offline, reopenable archive for mail that must retain distinct arrivals
# without storing duplicate message bodies.
#
# The archive deliberately does not talk to a server.  Callers supply values
# from FETCH and COPYUID/APPENDUID responses, and the archive records:
#
# * logical arrivals (one per delivery, even when Message-ID is reused),
# * physical mailbox locations (one per copied UID),
# * deduplicated bodies (addressed by SHA-256),
# * MIME attachment slots (including empty attachments),
# * copy receipts and their verification evidence.
#
module Net
  class IMAP < Protocol
    require "json"
    require "fileutils"
    require "time"
    require "securerandom"
    require "digest"

    def self.coerce_time(value)
      case value
      when nil     then nil
      when Time    then value
      when Numeric then Time.at(value)
      else              Time.parse(String(value))
      end
    end

    # Net::IMAP::Archive is a small, file-backed reconciliation store.
    #
    # The archive separates *logical arrivals* from *mailbox locations*:
    #
    # * An Arrival is one delivery event.  Reusing a Message-ID never merges
    #   arrivals; each arrival keeps its own id, attachments, and received time.
    # * A MailboxEntry is one physically stored message at
    #   <tt>(mailbox, UIDVALIDITY, UID)</tt>.  Several entries can point to the
    #   same arrival (for example: the original mailbox and a copy destination).
    # * Bodies are stored once per SHA-256 content id.  Identical bodies share
    #   one blob, while their entries and attachments remain independent.
    #
    # Receipts are never applied based on a numeric UID alone.  A receipt
    # whose UIDVALIDITY is not the destination's current UIDVALIDITY is kept
    # pending, even when its assigned UID happens to match a newer message.
    #
    # Example:
    #
    #   archive = Net::IMAP::Archive.new(dir: "mail-archive")
    #   first = archive.add_arrival(
    #     content: inspection_form, message_id: "<form-1@vendor>",
    #     mailbox: "INBOX", uidvalidity: 100, uid: 10,
    #   )
    #   second = archive.add_arrival(
    #     content: inspection_form, message_id: "<form-1@vendor>",
    #     mailbox: "INBOX", uidvalidity: 100, uid: 11,
    #     attachments: [{part: "2", filename: "empty.txt",
    #                    content_type: "text/plain", size: 0}],
    #   )
    #   archive.add_copy(origin: first, mailbox: "Archive/incoming",
    #                    uidvalidity: 200, uid: 42)
    #   archive.save
    #
    #   reopened = Net::IMAP::Archive.load("mail-archive")
    #   reopened.summary
    #   #=> { arrivals: 2, source_locations: 3, distinct_contents: 1, ... }
    #
    class Archive

      MANIFEST_NAME   = "manifest.json"
      SOURCES_NAME    = "sources.json"
      ATTACHMENTS_NAME = "attachments.json"
      BLOBS_DIRNAME   = "blobs"
      ATTACHMENT_BLOBS_DIRNAME = "attachments"
      FORMAT_VERSION  = 1

      # Raised for an invalid archive record or an inconsistent operation.
      class InvalidRecord < DataFormatError
      end

      # One logical delivery.
      #
      # An arrival never contains a mailbox location: locations are recorded
      # separately by MailboxEntry.  This makes copies and same-Message-ID
      # deliveries independent.
      class Arrival < Data.define(
        :id, :message_id, :subject, :content_id, :bytes, :arrived_at,
        :attachments, :replaces
      )
        def initialize(id:, content_id:, bytes:, arrived_at:,
                       message_id: nil, subject: nil, attachments: [],
                       replaces: nil)
          id          = String(id)
          content_id  = String(content_id)
          bytes       = Integer(bytes)
          arrived_at  = Net::IMAP.coerce_time(arrived_at)
          message_id  = message_id && String(message_id)
          subject     = subject && String(subject)
          attachments = Array(attachments).map {
            _1.is_a?(Attachment) ? _1 : Attachment.new(**_1.transform_keys(&:to_sym))
          }
          replaces    = replaces && String(replaces)
          super
        end

        def with(**changes) = self.class.new(**to_h.merge(changes))

        def empty_attachments = attachments.select(&:empty?)

        def to_h
          {
            id: id,
            message_id: message_id,
            subject: subject,
            content_id: content_id,
            bytes: bytes,
            arrived_at: arrived_at.utc.iso8601,
            attachments: attachments.map(&:to_h),
            replaces: replaces,
          }
        end
      end

      # A physical mailbox message at <tt>(mailbox, UIDVALIDITY, UID)</tt>.
      #
      # +arrival_id+ is +nil+ until the entry has been linked to a logical
      # arrival.  A copied message is normally an entry linked to the origin
      # arrival, not a new arrival.
      class MailboxEntry < Data.define(
        :mailbox, :uidvalidity, :uid, :content_id, :message_id, :subject,
        :arrival_id, :kind, :note, :received_at
      )
        def initialize(mailbox:, uidvalidity:, uid:, content_id: nil, message_id: nil,
                       subject: nil, arrival_id: nil, kind: "foreign", note: nil,
                       received_at: Time.now)
          mailbox     = String(mailbox)
          uidvalidity = Integer(uidvalidity)
          uid         = Integer(uid)
          content_id  = content_id && String(content_id)
          message_id  = message_id && String(message_id)
          subject     = subject && String(subject)
          arrival_id  = arrival_id && String(arrival_id)
          kind        = String(kind)
          note        = note && String(note)
          received_at = Net::IMAP.coerce_time(received_at)
          super
        end

        def key = [mailbox, uidvalidity, uid]

        # A stable string form of #key, suitable for manifests and reports.
        def key_string = "%s/%d/%d" % key

        def linked? = !arrival_id.nil?

        def with(**changes) = self.class.new(**to_h.merge(changes))

        def to_h
          {
            mailbox: mailbox,
            uidvalidity: uidvalidity,
            uid: uid,
            content_id: content_id,
            message_id: message_id,
            subject: subject,
            arrival_id: arrival_id,
            kind: kind,
            note: note,
            received_at: received_at.utc.iso8601,
          }
        end
      end

      # One MIME attachment slot.
      #
      # An empty attachment intentionally has its own record, even when no
      # bytes are stored.  #readable returns a deterministic text line for
      # exports and manual reconciliation.
      class Attachment < Data.define(
        :part, :filename, :content_type, :content_id, :size, :disposition,
        :sha256
      )
        def initialize(part:, filename: nil, content_type: nil, content_id: nil,
                       size: nil, disposition: nil, sha256: nil)
          part         = String(part)
          filename     = filename && String(filename)
          content_type = content_type && String(content_type)
          content_id   = content_id && String(content_id)
          size         = size && Integer(size)
          disposition  = disposition && String(disposition)
          sha256       = sha256 && String(sha256)
          super
        end

        def empty? = size.nil? || size.zero?

        # True when the attachment has stored bytes.  An empty attachment
        # intentionally has no #sha256.
        def stored? = !sha256.nil?

        def readable
          "attachment(part=%p filename=%p content_type=%p size=%p " \
          "content_id=%p sha256=%p)" % [
            part, filename, content_type, size, content_id, sha256
          ]
        end

        def to_h
          { part: part, filename: filename, content_type: content_type,
            content_id: content_id, size: size, disposition: disposition,
            sha256: sha256 }
        end
      end

      # The observed UIDVALIDITY range for a mailbox.  A new UIDVALIDITY
      # retires the previous version; the retired version is retained as
      # evidence for late receipts.
      class MailboxVersion < Data.define(
        :mailbox, :uidvalidity, :uidnext, :first_seen, :retired_at
      )
        def initialize(mailbox:, uidvalidity:, uidnext: nil, first_seen:,
                       retired_at: nil)
          mailbox     = String(mailbox)
          uidvalidity = Integer(uidvalidity)
          uidnext     = uidnext && Integer(uidnext)
          first_seen  = Net::IMAP.coerce_time(first_seen)
          retired_at  = Net::IMAP.coerce_time(retired_at)
          super
        end

        def current? = retired_at.nil?

        def with(**changes) = self.class.new(**to_h.merge(changes))

        def to_h
          { mailbox: mailbox, uidvalidity: uidvalidity, uidnext: uidnext,
            first_seen: first_seen.utc.iso8601,
            retired_at: retired_at&.utc&.iso8601 }
        end
      end

      # A COPYUID or APPENDUID receipt.
      #
      # +status+ is one of +"unresolved"+, +"pending"+, or +"applied"+.
      # Pending receipts retain #evidence, including any UID collision
      # evidence, so a later verification can decide what to do.
      class Receipt < Data.define(
        :id, :kind, :uidvalidity, :destination, :source_mailbox,
        :source_uidvalidity, :source_uids, :assigned_uids, :message_id,
        :observed_at, :status, :origin_id, :assigned_ids, :evidence,
        :resolution, :resolved_at
      )
        KINDS = %w[COPYUID APPENDUID].freeze
        STATUSES = %w[unresolved pending applied].freeze

        def initialize(kind:, uidvalidity:, destination:, assigned_uids:,
                       id: nil, source_mailbox: nil, source_uidvalidity: nil,
                       source_uids: nil, message_id: nil, observed_at: Time.now,
                       status: "unresolved", origin_id: nil, assigned_ids: [],
                       evidence: {}, resolution: nil, resolved_at: nil)
          kind = String(kind).upcase
          KINDS.include?(kind) or raise InvalidRecord, "unsupported receipt kind: #{kind.inspect}"
          uidvalidity = Integer(uidvalidity)
          destination = String(destination)
          assigned_uids = SequenceSet[assigned_uids]
          source_uids   = source_uids.nil? ? nil : SequenceSet[source_uids]
          source_mailbox = source_mailbox && String(source_mailbox)
          source_uidvalidity = source_uidvalidity && Integer(source_uidvalidity)
          message_id = message_id && String(message_id)
          observed_at = Net::IMAP.coerce_time(observed_at)
          status = String(status)
          STATUSES.include?(status) or raise InvalidRecord, "invalid receipt status: #{status.inspect}"
          origin_id = origin_id && String(origin_id)
          assigned_ids = Array(assigned_ids).map(&:to_s)
          evidence = (evidence || {}).to_h.transform_keys(&:to_s)
          resolution = resolution && String(resolution)
          resolved_at = Net::IMAP.coerce_time(resolved_at)
          if assigned_uids.include_star?
            raise InvalidRecord, "receipt uid-set cannot contain '*'"
          end
          if source_uids&.include_star?
            raise InvalidRecord, "receipt source uid-set cannot contain '*'"
          end
          id = String(id) if id
          super
        end

        def pairs
          return [] unless source_uids
          return [] unless source_uids.count_with_duplicates ==
                           assigned_uids.count_with_duplicates
          source_uids.each_ordered_number.zip(assigned_uids.each_ordered_number).to_a
        end

        def unresolved? = status == "unresolved"
        def pending?    = status == "pending"
        def applied?    = status == "applied"

        def collision_evidence
          Array(evidence["collisions"])
        end

        def collision? = collision_evidence.any?

        def with(**changes) = self.class.new(**to_h.merge(changes))

        def to_h
          {
            id: id,
            kind: kind,
            uidvalidity: uidvalidity,
            destination: destination,
            source_mailbox: source_mailbox,
            source_uidvalidity: source_uidvalidity,
            source_uids: source_uids&.to_s,
            assigned_uids: assigned_uids.to_s,
            message_id: message_id,
            observed_at: observed_at.utc.iso8601,
            status: status,
            origin_id: origin_id,
            assigned_ids: assigned_ids,
            evidence: evidence,
            resolution: resolution,
            resolved_at: resolved_at&.utc&.iso8601,
          }
        end
      end

      # Opens +dir+, creating it when necessary.  With +dir: nil+ the archive
      # is memory-only and #save raises.
      def initialize(dir: nil)
        @dir = dir && File.expand_path(String(dir))
        @arrivals = {}
        @entries  = {}
        @receipts = {}
        @mailboxes = {}
        @blobs = {}
        @attachment_blobs = {}
        @attachment_index = nil
        @dirty = false
        @events = []
        @format_version = FORMAT_VERSION
        @receipt_seq = 0
        if @dir
          FileUtils.mkdir_p(@dir)
          FileUtils.mkdir_p(blobs_path)
          FileUtils.mkdir_p(attachment_blobs_path)
          load! if File.exist?(manifest_path)
        end
      end

      attr_reader :dir

      def persistent? = !@dir.nil?

      # All logical arrivals, in insertion order.
      def arrivals = @arrivals.values

      # Number of logical arrivals.
      def arrival_count = @arrivals.size
      alias size arrival_count

      def arrival(id)
        id = id.id if id.is_a?(Arrival)
        @arrivals.fetch(String(id)) do
          raise KeyError, "unknown arrival: #{id.inspect}"
        end
      end

      # All physical mailbox entries.
      def entries = @entries.values

      # Number of physical mailbox entries.
      def entry_count = @entries.size

      def entry(mailbox:, uidvalidity:, uid:)
        @entries.fetch(entry_key(mailbox, uidvalidity, uid)) do
          raise KeyError, "unknown mailbox entry: #{[mailbox, uidvalidity, uid].inspect}"
        end
      end

      # Mailbox entries linked to +arrival_or_id+.
      def sources_for(arrival_or_id)
        id = arrival_or_id.is_a?(Arrival) ? arrival_or_id.id : String(arrival_or_id)
        entries.select { _1.arrival_id == id }
      end

      # Number of locations linked to logical arrivals.  Foreign entries are
      # excluded.
      def source_location_count
        entries.count(&:linked?)
      end

      # All receipts, including applied and pending receipts.
      def receipts = @receipts.values

      def receipt(id)
        @receipts.fetch(String(id)) do
          raise KeyError, "unknown receipt: #{id.inspect}"
        end
      end

      def pending_receipts = receipts.select(&:pending?)
      def applied_receipts = receipts.select(&:applied?)

      # All mailbox versions, including retired versions.
      def mailbox_versions(mailbox = nil)
        return @mailboxes.values.flatten if mailbox.nil?
        Array(@mailboxes[String(mailbox)]).dup
      end

      def current_version(mailbox)
        versions = Array(@mailboxes[String(mailbox)])
        versions.find(&:current?) || versions.last
      end

      def current_uidvalidity(mailbox)
        current_version(mailbox)&.uidvalidity
      end

      # :call-seq: add_arrival(content:, mailbox:, uidvalidity:, uid:, **opts) -> Arrival
      #
      # Records one logical delivery and its first physical mailbox entry.
      # Identical bodies are stored once.  Reusing +message_id+ is allowed and
      # always creates a separate Arrival.
      def add_arrival(content:, mailbox:, uidvalidity:, uid:, id: nil,
                      message_id: nil, subject: nil, arrived_at: Time.now,
                      attachments: [], replaces: nil, note: "primary")
        content = String(content).b
        content_id = sha256(content)
        arrival_id = id && String(id)
        arrival_id ||= "%s/%d/%d" % [mailbox, Integer(uidvalidity), Integer(uid)]
        if @arrivals.key?(arrival_id)
          raise InvalidRecord, "duplicate arrival id: #{arrival_id.inspect}"
        end

        @blobs[content_id] = content
        attachments = normalize_attachments(attachments)
        @attachment_index = nil unless attachments.empty?

        arrival = Arrival.new(
          id: arrival_id, message_id: message_id, subject: subject,
          content_id: content_id, bytes: content.bytesize,
          arrived_at: arrived_at, attachments: attachments,
          replaces: replaces
        )
        @arrivals[arrival.id] = arrival
        @dirty = true

        add_mailbox_entry(
          mailbox: mailbox, uidvalidity: uidvalidity, uid: uid,
          content_id: content_id, message_id: message_id, subject: subject,
          arrival_id: arrival.id, kind: "primary", note: note,
          received_at: arrived_at, current: true
        )
        @events << { "event" => "add_arrival", "id" => arrival.id,
                     "at" => Time.now.utc.iso8601 }
        arrival
      end
      alias add add_arrival

      # Records a physical mailbox entry.  When +arrival_id+ is given, the
      # entry becomes a source location for that arrival.  Linking an existing
      # unlinked entry is allowed; relinking it to a different arrival is not.
      #
      # +current+ controls whether this UIDVALIDITY becomes current for the
      # mailbox.  Historical copy locations should pass <tt>current: false</tt>.
      def add_mailbox_entry(mailbox:, uidvalidity:, uid:, content_id: nil,
                            message_id: nil, subject: nil, arrival_id: nil,
                            kind: "foreign", note: nil, received_at: Time.now,
                            current: false)
        mailbox     = String(mailbox)
        uidvalidity = Integer(uidvalidity)
        uid         = Integer(uid)
        arrival_id  = arrival_id && String(arrival_id)
        if arrival_id
          origin = arrival(arrival_id)
          content_id ||= origin.content_id
          if String(content_id) != origin.content_id
            raise InvalidRecord, "entry content does not match arrival #{arrival_id.inspect}"
          end
          message_id ||= origin.message_id
          subject ||= origin.subject
        end

        observe_mailbox(
          mailbox: mailbox, uidvalidity: uidvalidity,
          current: current, at: received_at
        )

        key = entry_key(mailbox, uidvalidity, uid)
        existing = @entries[key]
        if existing
          if arrival_id && existing.arrival_id && existing.arrival_id != arrival_id
            raise InvalidRecord, "entry already linked to #{existing.arrival_id.inspect}"
          end
          return existing if arrival_id.nil? || existing.arrival_id == arrival_id
          entry = existing.with(
            arrival_id: arrival_id, kind: kind, note: note || existing.note,
            content_id: content_id || existing.content_id,
            message_id: message_id || existing.message_id,
            subject: subject || existing.subject
          )
          @entries[key] = entry
          @events << { "event" => "link_entry", "key" => key,
                       "arrival_id" => arrival_id,
                       "at" => Time.now.utc.iso8601 }
          return entry
        end

        entry = MailboxEntry.new(
          mailbox: mailbox, uidvalidity: uidvalidity, uid: uid,
          content_id: content_id, message_id: message_id, subject: subject,
          arrival_id: arrival_id, kind: kind, note: note,
          received_at: received_at
        )
        @entries[key] = entry
        entry
      end

      # Records an unrelated physical message, for example a new message in a
      # destination mailbox after maintenance.  This does not increase the
      # logical arrival count, but it is used as UID collision evidence.
      def add_unrelated_entry(mailbox:, uidvalidity:, uid:, content_id: nil,
                              message_id: nil, subject: nil, note: nil,
                              received_at: Time.now)
        add_mailbox_entry(
          mailbox: mailbox, uidvalidity: uidvalidity, uid: uid,
          content_id: content_id, message_id: message_id, subject: subject,
          arrival_id: nil, kind: "unrelated", note: note,
          received_at: received_at, current: true
        )
      end

      # Records a copy of +origin+ at the destination.  No new Arrival is
      # created: the copy is a source location of the same logical arrival.
      def add_copy(origin:, mailbox:, uidvalidity:, uid:, content_id: nil,
                   note: "copy", current: false, received_at: Time.now)
        origin = arrival(origin)
        add_mailbox_entry(
          mailbox: mailbox, uidvalidity: uidvalidity, uid: uid,
          content_id: content_id || origin.content_id,
          arrival_id: origin.id, kind: "copy", note: note,
          received_at: received_at, current: current
        )
      end

      # Records a copy from a Net::IMAP::CopyUIDData or AppendUIDData object
      # (as returned in a tagged response code by Net::IMAP#uid_copy or
      # #append).  When +origin+ is nil, the receipt remains unresolved until
      # the destination entries are observed.
      def add_copyuid_receipt(copyuid, origin: nil, destination:,
                              source_mailbox: nil, source_uidvalidity: nil,
                              message_id: nil, kind: nil, **opts)
        unless copyuid.respond_to?(:uidvalidity) &&
               copyuid.respond_to?(:assigned_uids)
          raise ArgumentError, "expected a CopyUIDData or AppendUIDData object"
        end
        kind ||= copyuid.respond_to?(:source_uids) ? "COPYUID" : "APPENDUID"
        source_uids = copyuid.source_uids if kind == "COPYUID"
        receipt = add_receipt(
          kind: kind,
          uidvalidity: copyuid.uidvalidity,
          destination: destination,
          source_mailbox: source_mailbox,
          source_uidvalidity: source_uidvalidity,
          source_uids: source_uids,
          assigned_uids: copyuid.assigned_uids,
          message_id: message_id,
          **opts
        )
        if origin
          entries = copyuid.assigned_uids.each_ordered_number.map { |uid|
            add_copy(
              origin: origin, mailbox: destination,
              uidvalidity: copyuid.uidvalidity, uid: uid,
              note: "copied from receipt"
            )
          }
          update_receipt(
            receipt, status: "applied", origin_id: arrival(origin).id,
            assigned_ids: entries.map(&:key_string),
            resolution: "copyuid_response",
            evidence: { "reason" => "copyuid_response" }
          )
        end
        receipt
      end

      # Confirms an out-of-band copy relation.  This adds the destination
      # location to +origin+ and, when +receipt+ is given, marks that receipt
      # as applied.  Published arrivals and their attachments are untouched.
      def confirm_copy(origin:, mailbox:, uidvalidity:, uid:, receipt: nil,
                       note: "confirmed copy", content_id: nil,
                       received_at: Time.now)
        origin = arrival(origin)
        uid    = Integer(uid)
        entry  = add_copy(
          origin: origin, mailbox: mailbox, uidvalidity: uidvalidity, uid: uid,
          content_id: content_id, note: note, current: false,
          received_at: received_at
        )

        if receipt
          record = receipt.is_a?(Receipt) ? receipt : receipt(receipt)
          if record.uidvalidity != Integer(uidvalidity)
            raise InvalidRecord, "receipt uidvalidity does not match confirmed copy"
          end
          unless record.assigned_uids.include?(uid)
            raise InvalidRecord, "receipt does not assign UID #{uid}"
          end
          update_receipt(
            record,
            status: "applied",
            origin_id: origin.id,
            assigned_ids: [entry.key_string],
            resolution: "confirmed_copy",
            evidence: record.evidence.merge(
              "reason" => "confirmed_copy",
              "confirmed_key" => entry.key_string
            ),
            resolved_at: Time.now
          )
        end
        entry
      end

      # Registers a receipt without applying it.  A receipt is identified by
      # its id; when no id is given, a unique id is generated.
      def add_receipt(receipt = nil, **fields)
        receipt = Receipt.new(**receipt.transform_keys(&:to_sym)) if receipt.is_a?(Hash)
        receipt ||= Receipt.new(**fields)
        if @receipts.key?(receipt.id)
          raise InvalidRecord, "duplicate receipt id: #{receipt.id.inspect}"
        end
        receipt = receipt.with(id: next_receipt_id(receipt)) if receipt.id.nil?
        observe_receipt_mailbox(receipt)
        @receipts[receipt.id] = receipt
        @events << { "event" => "add_receipt", "id" => receipt.id,
                     "kind" => receipt.kind,
                     "uidvalidity" => receipt.uidvalidity,
                     "at" => Time.now.utc.iso8601 }
        receipt
      end

      # Evaluates unresolved receipts (or a specific receipt) against the
      # current mailbox state.
      #
      # Returns a report hash with +applied+, +pending+, and +unresolved+
      # receipt arrays.  Pending receipts retain collision evidence and are
      # never applied merely because their numeric UID matches another message.
      def reconcile(receipt = nil)
        targets = if receipt.nil?
                    receipts.select(&:unresolved?)
                  elsif receipt.is_a?(Receipt)
                    [@receipts.fetch(receipt.id, receipt)]
                  else
                    [self.receipt(receipt)]
                  end
        report = { applied: [], pending: [], unresolved: [] }
        targets.each do |record|
          record = @receipts.fetch(record.id, record)
          next report[:applied] << record if record.applied?

          result = evaluate_receipt(record)
          case result
          in [:applied, updates]
            updated = update_receipt(record, **updates)
            report[:applied] << updated
          in [:pending, reason, evidence]
            updated = update_receipt(
              record, status: "pending", evidence: evidence(
                record, reason: reason, details: evidence
              ), resolution: nil, resolved_at: nil
            )
            report[:pending] << updated
          in [:unresolved, reason, evidence]
            updated = update_receipt(
              record, status: "unresolved",
              evidence: evidence(record, reason: reason, details: evidence),
              resolution: nil, resolved_at: nil
            )
            report[:unresolved] << updated
          end
        end
        report
      end
      alias reconcile_all reconcile

      # Reconciles all pending receipts again after new evidence (for example,
      # after a confirmed copy).  Applied receipts are not changed.
      def reconcile_pending
        reconcile
      end

      # Returns collision evidence for all pending receipts.
      def collisions
        pending_receipts.select(&:collision?).map { |r|
          { receipt_id: r.id, evidence: r.evidence }
        }
      end

      # Returns the bytes for an arrival's body, verifying the hash.
      def content_for(arrival_or_id)
        record = arrival_or_id.is_a?(Arrival) ? arrival_or_id : arrival(arrival_or_id)
        data = @blobs[record.content_id]
        data ||= read_blob(record.content_id)
        actual = sha256(data)
        unless actual == record.content_id
          raise InvalidRecord, "content hash mismatch for #{record.id.inspect}"
        end
        data
      end

      # Returns all arrivals sharing +content_id+.
      def arrivals_for_content(content_id)
        cid = String(content_id)
        arrivals.select { _1.content_id == cid }
      end

      # Number of distinct stored bodies.
      def content_count = arrivals.map(&:content_id).uniq.size

      # Returns every attachment record with its arrival id and readable text.
      def attachment_records
        arrivals.flat_map { |record|
          record.attachments.map { |attachment|
            attachment.to_h.merge(
              arrival_id: record.id,
              empty: attachment.empty?,
              stored: attachment.stored?,
              readable: attachment.readable
            )
          }
        }
      end

      # Returns the bytes for a stored attachment, verifying its hash.
      def attachment_content(attachment_or_sha256)
        digest = attachment_or_sha256.is_a?(Attachment) ?
          attachment_or_sha256.sha256 : String(attachment_or_sha256)
        raise InvalidRecord, "empty attachment has no stored bytes" if digest.nil?
        data = @attachment_blobs[digest]
        data ||= read_attachment_blob(digest)
        unless sha256(data) == digest
          raise InvalidRecord, "attachment hash mismatch for #{digest.inspect}"
        end
        data
      end

      # Distinct attachment payloads, grouped by their SHA-256 digest.
      def attachment_content_index
        @attachment_index ||= begin
          stored = arrivals.flat_map(&:attachments).select(&:stored?)
          stored.map(&:sha256).uniq.to_h { |digest|
            reference = stored.find { _1.sha256 == digest }
            [digest, {
              sha256: digest,
              size: reference.size,
              content_type: reference.content_type,
              filename: reference.filename,
              arrivals: arrivals.select { |a|
                a.attachments.any? { _1.sha256 == digest }
              }.map(&:id),
            }]
          }
        end
      end

      # Records a UIDVALIDITY change for a mailbox, retiring old versions.
      # Retired versions remain available for late-receipt evidence.
      def record_maintenance(mailbox:, uidvalidity:, uidnext: nil,
                              at: Time.now)
        mailbox = String(mailbox)
        uidvalidity = Integer(uidvalidity)
        versions = (@mailboxes[mailbox] ||= [])
        existing = versions.find { _1.uidvalidity == uidvalidity }
        versions.map! { |v|
          if v.uidvalidity == uidvalidity
            v.with(uidnext: uidnext || v.uidnext, retired_at: nil)
          elsif v.current?
            v.with(retired_at: at)
          else
            v
          end
        }
        unless existing
          versions << MailboxVersion.new(
            mailbox: mailbox, uidvalidity: uidvalidity,
            uidnext: uidnext, first_seen: at, retired_at: nil
          )
        end
        @mailboxes[mailbox] = versions.sort_by(&:first_seen)
        @events << { "event" => "maintenance", "mailbox" => mailbox,
                     "uidvalidity" => uidvalidity,
                     "at" => Time.now.utc.iso8601 }
        current_version(mailbox)
      end

      # Summary suitable for #audit and reopen reports.
      def summary
        {
          arrivals: arrival_count,
          source_locations: source_location_count,
          mailbox_entries: entry_count,
          distinct_contents: content_count,
          attachment_records: attachment_records.size,
          attachment_contents: attachment_content_index.size,
          attachments: arrivals.sum { _1.attachments.size },
          empty_attachments: arrivals.sum { _1.empty_attachments.size },
          applied_receipts: applied_receipts.size,
          pending_receipts: pending_receipts.size,
          unresolved_receipts: receipts.count(&:unresolved?),
          collisions: collisions.size,
          mailbox_versions: mailbox_versions.size,
          foreign_entries: entry_count - source_location_count,
        }
      end

      # Verifies the manifest against the stored bodies and returns a
      # JSON-friendly audit record.  +ok+ is false when any integrity check
      # fails.
      def audit
        errors = []
        arrivals.each do |record|
          begin
            data = audit_blob(record.content_id)
            errors << "arrival #{record.id}: byte size mismatch" unless
              data.bytesize == record.bytes
          rescue => exception
            errors << "arrival #{record.id}: #{exception.message}"
          end
          record.attachments.each do |attachment|
            next unless attachment.stored?
            begin
              data = audit_attachment(attachment.sha256)
              unless sha256(data) == attachment.sha256
                errors << "arrival #{record.id}: attachment #{attachment.part} hash mismatch"
              end
              if attachment.size && data.bytesize != attachment.size
                errors << "arrival #{record.id}: attachment #{attachment.part} size mismatch"
              end
            rescue => exception
              errors << "arrival #{record.id}: attachment #{attachment.part}: #{exception.message}"
            end
          end
        end
        entries.each do |entry|
          next unless entry.arrival_id
          begin
            origin = arrival(entry.arrival_id)
            errors << "entry #{entry.key_string}: content mismatch" unless
              entry.content_id == origin.content_id
          rescue KeyError
            errors << "entry #{entry.key_string}: missing arrival #{entry.arrival_id}"
          end
        end
        receipts.each do |record|
          if record.applied?
            begin
              arrival(record.origin_id) if record.origin_id
            rescue KeyError
              errors << "receipt #{record.id}: missing origin #{record.origin_id}"
            end
          elsif record.pending?
            errors << "receipt #{record.id}: pending without evidence" if
              record.evidence.empty?
          end
        end
        arrivals.each do |record|
          record.empty_attachments.each do |attachment|
            errors << "arrival #{record.id}: empty attachment has no record" if
              attachment.readable.empty?
          end
        end
        {
          ok: errors.empty?,
          errors: errors,
          summary: summary,
          contents: arrivals.map { |record|
            { arrival_id: record.id, content_id: record.content_id,
              bytes: record.bytes, attachments: record.attachments.map(&:to_h) }
          },
          receipts: receipts.map { |record| record.to_h },
        }
      end

      def verify!
        result = audit
        raise InvalidRecord, result[:errors].join("; ") unless result[:ok]
        result
      end

      # JSON-ready manifest.  Bodies and attachment payloads are not embedded;
      # their blobs live under +blobs/+ and +attachments/+.
      def to_h
        {
          "format_version" => @format_version,
          "generated_at" => Time.now.utc.iso8601,
          "arrivals" => arrivals.map(&:to_h),
          "entries" => entries.map(&:to_h),
          "mailboxes" => @mailboxes.transform_values { |versions|
            versions.map(&:to_h)
          },
          "receipts" => receipts.map(&:to_h),
          "content" => arrivals.map(&:content_id).uniq.to_h { |cid|
            [cid, arrivals_for_content(cid).map(&:id)]
          },
          "attachment_content" => attachment_content_index,
          "events" => @events,
        }
      end

      # Writes blobs and the manifest atomically.  Also writes a readable
      # +sources.json+ index of mailbox locations and +attachments.json+.
      def save
        persistent? or raise Error, "archive has no directory"
        FileUtils.mkdir_p(blobs_path)
        FileUtils.mkdir_p(attachment_blobs_path)
        arrivals.map(&:content_id).uniq.each do |content_id|
          data = @blobs[content_id] || read_blob(content_id)
          write_blob(content_id, data)
        end
        attachment_content_index.each do |digest, meta|
          data = @attachment_blobs[digest]
          data ||= read_attachment_blob(digest)
          write_attachment_blob(digest, data)
        end
        atomic_write(manifest_path, JSON.pretty_generate(to_h))
        atomic_write(sources_path, JSON.pretty_generate(sources_export))
        atomic_write(attachments_path, JSON.pretty_generate(
          "content" => attachment_content_index,
          "records" => attachment_records,
        ))
        @dirty = false
        self
      end

      # Reopens an archive from disk.
      def self.load(dir)
        new(dir: dir)
      end

      # A readable mirror of every mailbox location, grouped by arrival.
      def sources_export
        arrivals.map { |record|
          {
            arrival_id: record.id,
            message_id: record.message_id,
            content_id: record.content_id,
            attachments: record.attachments.map(&:to_h),
            sources: sources_for(record).map(&:to_h),
          }
        }
      end

      private

      def manifest_path = File.join(@dir, MANIFEST_NAME)
      def sources_path  = File.join(@dir, SOURCES_NAME)
      def attachments_path = File.join(@dir, ATTACHMENTS_NAME)
      def blobs_path    = File.join(@dir, BLOBS_DIRNAME)
      def attachment_blobs_path = File.join(@dir, ATTACHMENT_BLOBS_DIRNAME)
      def blob_path(content_id) = File.join(blobs_path, String(content_id))
      def attachment_blob_path(digest) = File.join(attachment_blobs_path, String(digest))

      def sha256(bytes)
        Digest::SHA256.hexdigest(bytes)
      end

      def entry_key(mailbox, uidvalidity, uid)
        "%s/%d/%d" % [String(mailbox), Integer(uidvalidity), Integer(uid)]
      end

      def next_receipt_id(record)
        @receipt_seq += 1
        "receipt-%s-%04d" % [record.kind.downcase, @receipt_seq]
      end

      def observe_mailbox(mailbox:, uidvalidity:, current:, at: Time.now,
                          uidnext: nil)
        mailbox = String(mailbox)
        uidvalidity = Integer(uidvalidity)
        versions = (@mailboxes[mailbox] ||= [])
        existing = versions.find { _1.uidvalidity == uidvalidity }
        if existing.nil?
          versions << MailboxVersion.new(
            mailbox: mailbox, uidvalidity: uidvalidity,
            uidnext: uidnext, first_seen: at,
            retired_at: (current || versions.size == 1 && !current) ? nil : at
          )
        end
        if current
          versions.map! { |version|
            if version.uidvalidity == uidvalidity
              version.with(uidnext: uidnext || version.uidnext, retired_at: nil)
            elsif version.current?
              version.with(retired_at: at)
            else
              version
            end
          }
        end
        @mailboxes[mailbox] = versions.sort_by(&:first_seen)
        current_version(mailbox)
      end

      def observe_receipt_mailbox(record)
        versions = Array(@mailboxes[record.destination])
        if versions.empty?
          observe_mailbox(
            mailbox: record.destination, uidvalidity: record.uidvalidity,
            current: true, at: record.observed_at
          )
        elsif versions.none? { _1.uidvalidity == record.uidvalidity }
          observe_mailbox(
            mailbox: record.destination, uidvalidity: record.uidvalidity,
            current: false, at: record.observed_at
          )
        end
      end

      def collision_entries(record, version)
        record.assigned_uids.numbers.select { _1 <= 2**32 - 1 }.filter_map { |uid|
          entry = @entries[entry_key(record.destination, version.uidvalidity, uid)]
          next unless entry
          {
            "uid" => uid,
            "mailbox" => entry.mailbox,
            "uidvalidity" => entry.uidvalidity,
            "arrival_id" => entry.arrival_id,
            "message_id" => entry.message_id,
            "subject" => entry.subject,
            "kind" => entry.kind,
            "note" => entry.note,
          }
        }
      end

      def evidence(record, reason:, details: {})
        details = (details || {}).to_h.transform_keys(&:to_s)
        current = current_version(record.destination)
        details.merge(
          "reason" => String(reason),
          "receipt_uidvalidity" => record.uidvalidity,
          "current_uidvalidity" => current&.uidvalidity,
          "destination" => record.destination,
          "assigned_uids" => record.assigned_uids.to_s,
        )
      end

      # Returns an update hash for an applied receipt or a pending/unresolved
      # status.  UIDVALIDITY is checked before any numeric UID comparison.
      def evaluate_receipt(record)
        current = current_version(record.destination)
        if current.nil?
          return [:pending, "unknown_destination", {}]
        end

        if record.uidvalidity != current.uidvalidity
          collisions = collision_entries(record, current)
          return [:pending, "uidvalidity_superseded",
                  { "collisions" => collisions }]
        end

        # COPYUID may describe several UIDs.  Every assigned entry must resolve
        # to the same origin; a partially present assignment stays pending.
        targets = record.assigned_uids.numbers.filter_map { |uid|
          @entries[entry_key(record.destination, record.uidvalidity, uid)]
        }
        if targets.empty?
          return [:pending, "unknown_assigned", {}]
        end
        if targets.size != record.assigned_uids.numbers.size
          return [:pending, "unknown_assigned", {
            "present" => targets.map(&:key_string),
            "missing" => record.assigned_uids.numbers -
                         targets.map(&:uid),
          }]
        end
        target = targets.first

        if (record.source_uids || SequenceSet.empty).count_duplicates > 0
          return [:pending, "duplicate_source_uid_set", {
            "source_uids" => record.source_uids.to_s,
            "assigned_uids" => record.assigned_uids.to_s,
            "target_entry" => target.key_string,
          }]
        end

        origin, reason, details = find_origin(record)
        unless origin
          return [:pending, (reason || "unknown_source"), details || {}]
        end

        unless target.content_id == origin.content_id
          collisions = [{
            "uid" => target.uid,
            "arrival_id" => target.arrival_id,
            "content_id" => target.content_id,
            "message_id" => target.message_id,
            "subject" => target.subject,
          }]
          return [:pending, "content_mismatch", { "collisions" => collisions }]
        end

        # Never merge an entry that already belongs to another published
        # arrival.  A duplicate Message-ID is a separate arrival by design.
        if target.arrival_id && target.arrival_id != origin.id
          return [:pending, "assigned_to_other_arrival", {
            "arrival_id" => target.arrival_id,
            "origin_id" => origin.id,
          }]
        end

        if target.message_id && origin.message_id &&
            target.message_id != origin.message_id
          return [:pending, "message_id_mismatch", {
            "target_message_id" => target.message_id,
            "origin_message_id" => origin.message_id,
          }]
        end

        if target.arrival_id.nil?
          add_mailbox_entry(
            mailbox: target.mailbox, uidvalidity: target.uidvalidity,
            uid: target.uid, content_id: origin.content_id,
            message_id: target.message_id || origin.message_id,
            subject: target.subject || origin.subject,
            arrival_id: origin.id, kind: "copy",
            note: target.note || "receipt", received_at: target.received_at,
            current: false
          )
        end

        [:applied, {
          status: "applied",
          origin_id: origin.id,
          assigned_ids: [target.key_string],
          resolution: "reconcile",
          resolved_at: Time.now,
          evidence: record.evidence.merge(
            "reason" => "applied",
            "entry_key" => target.key_string
          )
        }]
      end

      # Returns [origin, reason, details].  +origin+ is nil when the receipt
      # does not identify exactly one logical arrival.
      def find_origin(record)
        if record.kind == "APPENDUID"
          return [nil, "missing_message_id", {}] unless record.message_id
          matches = arrivals.select { |a| a.message_id == record.message_id }
          return [matches.first, nil, nil] if matches.size == 1
          return [nil, matches.empty? ? "unknown_source" : "ambiguous_source",
                  { "arrival_ids" => matches.map(&:id) }]
        end

        pairs = record.pairs
        if pairs.empty?
          return [nil, "unpaired_source_uid_set", {
            "source_uids" => record.source_uids&.to_s,
            "assigned_uids" => record.assigned_uids.to_s,
          }]
        end

        origins = pairs.map { |source_uid, _assigned_uid|
          arrivals.select { |a|
            sources_for(a).any? { |entry|
              entry.mailbox == record.source_mailbox &&
                entry.uid == source_uid &&
                (record.source_uidvalidity.nil? ||
                 entry.uidvalidity == record.source_uidvalidity)
            }
          }
        }.flatten.uniq(&:id)

        return [nil, "unknown_source", {
          "source_mailbox" => record.source_mailbox,
          "source_uids" => record.source_uids&.to_s,
        }] if origins.empty?
        return [nil, "ambiguous_source", {
          "arrival_ids" => origins.map(&:id),
        }] if origins.size > 1
        [origins.first, nil, nil]
      end

      def update_receipt(record, **changes)
        changes[:status] ||= "applied" if changes[:origin_id]
        updated = record.with(**changes)
        @receipts[updated.id] = updated
        @events << { "event" => "update_receipt", "id" => updated.id,
                     "status" => updated.status,
                     "at" => Time.now.utc.iso8601 }
        updated
      end

      # Returns the authoritative bytes for an audit.  Persistent archives
      # read from disk after a save; unsaved in-memory arrivals are read from
      # the transient store.
      def audit_blob(content_id)
        if persistent? && !@dirty
          read_blob(content_id)
        else
          @blobs.fetch(content_id) { read_blob(content_id) }
        end
      end

      def audit_attachment(digest)
        if persistent? && !@dirty
          read_attachment_blob(digest)
        else
          @attachment_blobs.fetch(digest) { read_attachment_blob(digest) }
        end
      end

      def read_blob(content_id)
        path = blob_path(content_id)
        raise InvalidRecord, "missing body #{content_id.inspect}" unless File.exist?(path)
        data = File.binread(path)
        unless sha256(data) == String(content_id)
          raise InvalidRecord, "blob hash mismatch for #{content_id.inspect}"
        end
        data
      end

      def read_attachment_blob(digest)
        path = attachment_blob_path(digest)
        raise InvalidRecord, "missing attachment #{digest.inspect}" unless File.exist?(path)
        data = File.binread(path)
        unless sha256(data) == String(digest)
          raise InvalidRecord, "attachment hash mismatch for #{digest.inspect}"
        end
        data
      end

      def write_attachment_blob(digest, data)
        path = attachment_blob_path(digest)
        return if File.exist?(path) && File.size(path) == data.bytesize &&
                  sha256(File.binread(path)) == digest
        atomic_write(path, data)
      end

      # Accepts either Attachment instances or hashes.  Hash keys may be
      # symbols or strings and may include +data:+ (the payload bytes) or
      # +sha256:+ (a precomputed digest).
      def normalize_attachments(attachments)
        Array(attachments).map do |raw|
          next raw if raw.is_a?(Attachment)
          fields = raw.to_h.transform_keys(&:to_sym)
          data = fields.delete(:data)
          digest = fields[:sha256]
          if data
            data = String(data).b
            digest = sha256(data)
            @attachment_blobs[digest] = data
            @attachment_index = nil
            fields[:size] ||= data.bytesize
          end
          fields[:sha256] = digest if digest
          Attachment.new(**fields)
        end
      end

      def write_blob(content_id, data)
        path = blob_path(content_id)
        return if File.exist?(path) && File.size(path) == data.bytesize &&
                  sha256(File.binread(path)) == content_id
        atomic_write(path, data)
      end

      def atomic_write(path, data)
        temporary = "#{path}.tmp-#{Process.pid}-#{SecureRandom.hex(4)}"
        File.binwrite(temporary, data)
        File.rename(temporary, path)
      ensure
        File.unlink(temporary) if temporary && File.exist?(temporary)
      end

      def parse_time(value)
        Net::IMAP.coerce_time(value)
      end

      def load!
        data = JSON.parse(File.read(manifest_path)).transform_keys(&:to_s)
        version = Integer(data.fetch("format_version"))
        if version > FORMAT_VERSION
          raise InvalidRecord, "unsupported manifest version: #{version}"
        end
        @format_version = version
        @arrivals = data.fetch("arrivals").to_h { |raw|
          record = Arrival.new(
            id: raw.fetch("id"),
            message_id: raw["message_id"],
            subject: raw["subject"],
            content_id: raw.fetch("content_id"),
            bytes: raw.fetch("bytes"),
            arrived_at: parse_time(raw.fetch("arrived_at")),
            attachments: raw.fetch("attachments", []),
            replaces: raw["replaces"],
          )
          [record.id, record]
        }
        @entries = data.fetch("entries").to_h { |raw|
          record = MailboxEntry.new(
            mailbox: raw.fetch("mailbox"),
            uidvalidity: raw.fetch("uidvalidity"),
            uid: raw.fetch("uid"),
            content_id: raw["content_id"],
            message_id: raw["message_id"],
            subject: raw["subject"],
            arrival_id: raw["arrival_id"],
            kind: raw.fetch("kind", "foreign"),
            note: raw["note"],
            received_at: parse_time(raw.fetch("received_at")),
          )
          [entry_key(record.mailbox, record.uidvalidity, record.uid), record]
        }
        @mailboxes = data.fetch("mailboxes", {}).to_h { |mailbox, versions|
          [mailbox, versions.map { |raw|
            MailboxVersion.new(
              mailbox: raw.fetch("mailbox", mailbox),
              uidvalidity: raw.fetch("uidvalidity"),
              uidnext: raw["uidnext"],
              first_seen: parse_time(raw.fetch("first_seen")),
              retired_at: parse_time(raw["retired_at"]),
            )
          }.sort_by(&:first_seen)]
        }
        @receipts = data.fetch("receipts", []).to_h { |raw|
          record = Receipt.new(
            id: raw.fetch("id"),
            kind: raw.fetch("kind"),
            uidvalidity: raw.fetch("uidvalidity"),
            destination: raw.fetch("destination"),
            source_mailbox: raw["source_mailbox"],
            source_uidvalidity: raw["source_uidvalidity"],
            source_uids: raw["source_uids"],
            assigned_uids: raw.fetch("assigned_uids"),
            message_id: raw["message_id"],
            observed_at: parse_time(raw.fetch("observed_at")),
            status: raw.fetch("status", "unresolved"),
            origin_id: raw["origin_id"],
            assigned_ids: raw.fetch("assigned_ids", []),
            evidence: raw.fetch("evidence", {}),
            resolution: raw["resolution"],
            resolved_at: parse_time(raw["resolved_at"]),
          )
          [record.id, record]
        }
        @events = data.fetch("events", [])
        @attachment_index = data.fetch("attachment_content", {})
        @receipt_seq = @receipts.keys.filter_map { |id|
          id[/receipt-[a-z]+-(\d+)\z/, 1]&.to_i
        }.max || 0
        self
      end

    end
  end
end
