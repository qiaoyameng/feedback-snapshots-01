# frozen_string_literal: true

require "json"
require "fileutils"

require_relative "sequence_set"

module Net
  class IMAP

    ##
    # UIDCollector drives priority-ordered, byte-budgeted UID FETCH requests
    # for mailboxes whose candidates must be collected before a settlement
    # deadline, with at-least-once delivery guarantees.
    #
    # ==== Candidate priority
    #
    # Candidates are registered as either <tt>:high</tt> or <tt>:normal</tt>
    # priority.  Every high priority candidate is requested before any normal
    # priority candidate, regardless of UID numbering.  A normal candidate's
    # message flag never counts as collection: only archived content confirms a
    # candidate.
    #
    # ==== Byte budgeted requests
    #
    # The receiver only accepts a UID set segment of +uid_set_bytes+ ASCII
    # bytes (digits, colons, and commas all count).  #next_request returns one
    # SequenceSet part per call whose SequenceSet#valid_string fits the budget;
    # SequenceSet#each_part does the splitting.
    #
    # ==== Confirmation and retries
    #
    # A UID is only confirmed after its content has been archived locally.
    # Candidates that were requested but not confirmed are retried before any
    # new candidate is requested.  When content arrives but archiving fails,
    # the content is retained in a holding area and never deleted; a later
    # #retry_archive (or a process restart) retries the archive without
    # re-fetching the content.
    #
    # ==== Persistence and restart
    #
    # State is persisted as JSON under the collector directory.  After a
    # restart, confirmed candidates are skipped, only unconfirmed candidates
    # are re-requested, and the attachment receipts from earlier runs remain
    # available via #receipt.
    class UIDCollector

      # The high candidate priority.
      HIGH   = :high
      # The normal candidate priority.
      NORMAL = :normal

      PRIORITIES = [HIGH, NORMAL].freeze

      # Raised when a candidate or argument is invalid.
      Error = Class.new(ArgumentError)

      ##
      # :call-seq:
      #   UIDCollector.open(directory, uid_set_bytes: 4) -> collector
      #
      # Opens (or creates) a persisted collector in +directory+.
      def self.open(directory, uid_set_bytes: 4)
        new(directory: directory, uid_set_bytes: uid_set_bytes)
      end

      # The directory holding the persisted state, held content, and receipts.
      attr_reader :directory

      # The maximum ASCII byte length of each requested UID set segment.
      attr_reader :uid_set_bytes

      def initialize(directory:, uid_set_bytes: 4)
        @directory     = File.expand_path(directory)
        @uid_set_bytes = validate_bytes(uid_set_bytes)
        @state_path    = File.join(@directory, "state.json")
        @holding_dir   = File.join(@directory, "holding")
        @receipts_dir  = File.join(@directory, "receipts")
        FileUtils.mkdir_p([@holding_dir, @receipts_dir])
        @state = load_state || {"mailboxes" => {}}
      end

      # :call-seq:
      #   register(mailbox, candidates) -> self
      #
      # Replaces the candidate list for +mailbox+.  Each candidate is a hash
      # with:
      #
      # +uid+::        The message UID (required).
      # +priority+::   +:high+ (default) or +:normal+.
      # +content_ready+:: Whether the content may be fetched (default +true+).
      # +flagged+::    Whether the candidate carries the ordinary candidate
      #                flag (default +false+).  Flags never confirm collection.
      def register(mailbox, candidates)
        mailbox_state(mailbox).replace({
          "candidates"       => candidates.map { normalize_candidate(_1) },
          "requested"        => [],
          "confirmed"        => [],
          "archive_failures" => [],
          "closed"           => false,
        })
        save
        self
      end

      # Marks a not-yet-ready candidate as available for fetching.
      def mark_content_ready(mailbox, uid)
        candidate = fetch_candidate!(mailbox, uid)
        candidate["content_ready"] = true
        save
        self
      end

      ##
      # :call-seq:
      #   next_request(mailbox) -> SequenceSet or nil
      #
      # Returns the next UID set segment to fetch, or +nil+ when no candidate
      # is currently eligible.  Unconfirmed UIDs from an earlier request are
      # retried first; otherwise high priority candidates are requested before
      # normal ones.  The returned segment always fits #uid_set_bytes.
      def next_request(mailbox)
        box = mailbox_state(mailbox)
        return nil if box["closed"]
        uids = pending(box)
        if uids.empty?
          group = first_priority_group(box)
          return nil if group.empty?
          uids = group
        end
        part = take_part(uids)
        return nil if part.nil?
        box["requested"] |= part.numbers
        save
        part
      end

      ##
      # :call-seq:
      #   receive(mailbox, messages) {|mailbox, uid, content| receipt } -> hash
      #
      # Processes the FETCH responses for the last request.  +messages+ is an
      # enumerable of objects responding to +uid+ and +content+ (or +body+).
      # The block archives the content and returns a receipt string; raising
      # marks an archive failure without deleting the content.
      #
      # Returns a hash with the +:confirmed+ UIDs, +:archive_failures+, and
      # +:missing+ UIDs (requested but not present in the response).  A normal
      # candidate flag is never treated as confirmation.
      def receive(mailbox, messages, &archive)
        box       = mailbox_state(mailbox)
        requested = box["requested"].dup
        arrived   = {}
        messages.each do |message|
          uid     = Integer(message.uid)
          next unless requested.include?(uid)
          content = message.respond_to?(:content) ? message.content : message.body
          arrived[uid] = content
        end
        confirmed, failures = archive_arrived(mailbox, box, arrived, &archive)
        missing = requested - arrived.keys - confirmed - box["archive_failures"]
        box["requested"] -= confirmed
        save
        {confirmed: confirmed, archive_failures: failures, missing: missing}
      end

      ##
      # :call-seq:
      #   retry_archive(mailbox) {|mailbox, uid, content| receipt } -> hash
      #
      # Retries archiving held content (from an earlier archive failure)
      # without re-fetching anything.  Returns the same hash shape as
      # #receive.
      def retry_archive(mailbox, &archive)
        box       = mailbox_state(mailbox)
        confirmed = []
        failures  = []
        box["archive_failures"].dup.each do |uid|
          path = holding_path(mailbox, uid)
          unless File.file?(path)
            failures << uid
            next
          end
          receipt = archive.call(mailbox, uid, File.binread(path))
          write_receipt(mailbox, uid, receipt)
          File.unlink(path)
          box["archive_failures"].delete(uid)
          box["confirmed"] << uid
          box["requested"].delete(uid)
          confirmed << uid
        rescue => error
          record_failure(box, uid, error)
          failures << uid unless failures.include?(uid)
        end
        save
        {confirmed: confirmed, archive_failures: failures, missing: []}
      end

      # Returns whether every candidate's content is ready and confirmed, and
      # no held content remains.  A mailbox without candidates settles
      # immediately.
      def settled?(mailbox)
        box = mailbox_state(mailbox)
        return true if box["closed"]
        box["requested"].empty? &&
          box["archive_failures"].empty? &&
          box["candidates"].all? { _1["content_ready"] } &&
          ready_uids(box).all? { confirmed?(mailbox, _1) }
      end

      # Closes a settled mailbox and returns its settlement report.  Raises
      # Error if the mailbox still has outstanding work.
      def close(mailbox)
        unless settled?(mailbox)
          raise Error, "mailbox %p is not settled" % [mailbox]
        end
        box = mailbox_state(mailbox)
        box["closed"] = true
        save
        report(mailbox)
      end

      # Returns the settlement report for +mailbox+.
      def report(mailbox)
        box = mailbox_state(mailbox)
        {
          mailbox:          mailbox,
          candidates:       box["candidates"].map { _1["uid"] }.sort,
          confirmed:        box["confirmed"].sort,
          archive_failures: box["archive_failures"].sort,
          closed:           box["closed"],
        }
      end

      # Returns whether +uid+ has been confirmed for +mailbox+.
      def confirmed?(mailbox, uid)
        mailbox_state(mailbox)["confirmed"].include?(Integer(uid))
      end

      # Returns the receipt string previously handed in for +uid+, or +nil+.
      def receipt(mailbox, uid)
        path = receipt_path(mailbox, uid)
        File.file?(path) ? File.binread(path) : nil
      end

      # Returns the path of the receipt file for +uid+, whether or not it
      # exists yet.
      def receipt_path(mailbox, uid)
        File.join(mailbox_dir(@receipts_dir, mailbox), "#{Integer(uid)}.rcpt")
      end

      # Returns the UIDs that have been requested but not yet confirmed.
      def requested_uids(mailbox)
        mailbox_state(mailbox)["requested"].sort
      end

      # Returns the UIDs whose content is held after an archive failure.
      def held_uids(mailbox)
        mailbox_state(mailbox)["archive_failures"].sort
      end

      # Persists the collector state to disk.
      def save
        FileUtils.mkdir_p(@directory)
        tmp = "#{@state_path}.#{Process.pid}.#{Thread.current.object_id}"
        File.binwrite(tmp, JSON.generate(@state))
        File.rename(tmp, @state_path)
        self
      end

      private

      def validate_bytes(bytes)
        bytes = Integer(bytes)
        raise Error, "uid_set_bytes must be greater than zero" unless bytes.positive?
        bytes
      end

      def normalize_candidate(candidate)
        uid = Integer(candidate.fetch(:uid) { candidate.fetch("uid") })
        priority = candidate.fetch(:priority, HIGH)
        priority = priority.to_sym if priority.is_a?(String)
        unless PRIORITIES.include?(priority)
          raise Error, "invalid priority %p" % [priority]
        end
        {
          "uid"           => uid,
          "priority"      => priority.to_s,
          "content_ready" => candidate.fetch(:content_ready, true) != false,
          "flagged"       => candidate.fetch(:flagged, false) == true,
        }
      end

      def mailbox_state(mailbox)
        @state["mailboxes"][mailbox.to_s] ||= {
          "candidates"       => [],
          "requested"        => [],
          "confirmed"        => [],
          "archive_failures" => [],
          "closed"           => false,
        }
      end

      def fetch_candidate!(mailbox, uid)
        uid = Integer(uid)
        candidate = mailbox_state(mailbox)["candidates"].find { _1["uid"] == uid }
        raise Error, "no candidate %p for mailbox %p" % [uid, mailbox] unless candidate
        candidate
      end

      def pending(box)
        (box["requested"] - box["archive_failures"]).sort
      end

      def first_priority_group(box)
        busy = box["requested"] + box["confirmed"] + box["archive_failures"]
        eligible = box["candidates"]
          .select { _1["content_ready"] && !busy.include?(_1["uid"]) }
        priority = PRIORITIES.map(&:to_s).find do |name|
          eligible.any? { _1["priority"] == name }
        end
        return [] unless priority
        eligible.select { _1["priority"] == priority }
          .sort_by { _1["uid"] }
          .map { _1["uid"] }
      end

      def ready_uids(box)
        box["candidates"].select { _1["content_ready"] }.map { _1["uid"] }
      end

      def take_part(uids)
        return nil if uids.empty?
        SequenceSet.new(uids).each_part(@uid_set_bytes).first
      end

      def archive_arrived(mailbox, box, arrived)
        confirmed = []
        failures  = []
        arrived.each do |uid, content|
          begin
            write_holding(mailbox, uid, content)
            receipt = yield(mailbox, uid, content)
            write_receipt(mailbox, uid, receipt)
            discard_holding(mailbox, uid)
            box["confirmed"] << uid unless box["confirmed"].include?(uid)
            confirmed << uid
          rescue => error
            record_failure(box, uid, error)
            failures << uid
          end
        end
        [confirmed, failures]
      end

      def record_failure(box, uid, error)
        box["archive_failures"] << uid unless box["archive_failures"].include?(uid)
        box["requested"] << uid unless box["requested"].include?(uid)
        box["last_error"] = {"uid" => uid, "message" => error.message}
      end

      def write_holding(mailbox, uid, content)
        path = holding_path(mailbox, uid)
        FileUtils.mkdir_p(File.dirname(path))
        File.binwrite(path, content || "")
      end

      def discard_holding(mailbox, uid)
        path = holding_path(mailbox, uid)
        File.unlink(path) if File.file?(path)
      end

      def write_receipt(mailbox, uid, receipt)
        path = receipt_path(mailbox, uid)
        FileUtils.mkdir_p(File.dirname(path))
        File.binwrite(path, receipt || "")
      end

      def mailbox_dir(root, mailbox)
        safe = mailbox.to_s.gsub(/[^a-zA-Z0-9._-]/, "_")
        File.join(root, safe)
      end

      def holding_path(mailbox, uid)
        File.join(mailbox_dir(@holding_dir, mailbox), "#{Integer(uid)}.msg")
      end

      def load_state
        return nil unless File.file?(@state_path)
        state = JSON.parse(File.binread(@state_path))
        raise Error, "invalid collector state in %p" % [@state_path] unless state.is_a?(Hash)
        state
      end

    end
  end
end
