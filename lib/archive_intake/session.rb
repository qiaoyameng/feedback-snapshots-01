# frozen_string_literal: true

require "monitor"
require "securerandom"
require "time"

module ArchiveIntake
  # Receipts are the outward-facing result of an intake attempt. Their status
  # deliberately distinguishes a missing piece, a complete payload that does
  # not match its handover note, and a revision that has already been issued.
  class Receipt
    STATUS_LABELS = {
      missing: "缺件",
      complete_but_mismatched: "完整但不匹配",
      issued: "已出件",
      already_issued: "已出件（重复）",
      partial: "半件（未入账）",
      stale: "过期版次",
      conflicting: "同版冲突",
      awaiting_note: "待交接单"
    }.freeze

    attr_reader :id, :kind, :status, :path, :date, :archive_id, :version,
                :expected_sha256, :actual_sha256, :complete, :size,
                :evidence_sha256, :evidence_path, :evidence_partial,
                :item, :details, :created_at, :initial_status

    def initialize(attributes)
      attributes = attributes.transform_keys(&:to_s)
      @id = attributes["id"]
      @kind = attributes["kind"].to_sym if attributes["kind"]
      @status = attributes["status"].to_sym if attributes["status"]
      @initial_status = attributes["initial_status"].to_sym if attributes["initial_status"]
      @path = attributes["path"]
      @date = attributes["date"]
      @archive_id = attributes["archive_id"]
      @version = attributes["version"]
      @expected_sha256 = attributes["expected_sha256"]
      @actual_sha256 = attributes["actual_sha256"]
      @complete = attributes["complete"]
      @size = attributes["size"]
      @evidence_sha256 = attributes["evidence_sha256"]
      @evidence_path = attributes["evidence_path"]
      @evidence_partial = attributes["evidence_partial"]
      @item = attributes["item"] || {}
      @details = attributes["details"] || {}
      @created_at = attributes["created_at"]
    end

    def status_label
      STATUS_LABELS.fetch(status, status.to_s)
    end

    def missing?
      status == :missing
    end

    def complete_but_mismatched?
      status == :complete_but_mismatched
    end
    alias mismatched? complete_but_mismatched?

    def issued?
      status == :issued || status == :already_issued
    end

    def already_issued?
      status == :already_issued
    end

    def partial?
      status == :partial
    end

    def stale?
      status == :stale
    end

    def conflicting?
      status == :conflicting
    end

    def awaiting_note?
      status == :awaiting_note
    end

    def publication
      item["publication"]
    end

    def published?
      publication == "published"
    end

    def pending_review?
      publication == "pending_review"
    end

    def to_h
      {
        "id" => id,
        "kind" => kind&.to_s,
        "status" => status&.to_s,
        "status_label" => status_label,
        "path" => path,
        "date" => date,
        "archive_id" => archive_id,
        "version" => version,
        "expected_sha256" => expected_sha256,
        "actual_sha256" => actual_sha256,
        "complete" => complete,
        "size" => size,
        "evidence_sha256" => evidence_sha256,
        "evidence_path" => evidence_path,
        "evidence_partial" => evidence_partial,
        "item" => item,
        "details" => details,
        "created_at" => created_at,
        "initial_status" => initial_status&.to_s
      }
    end

    def inspect
      "#<ArchiveIntake::Receipt #{id} #{status_label} " \
        "#{date}/#{archive_id} v#{version}>"
    end
  end

  # A read-only view of one date/archive-number pair.
  class ItemSnapshot
    attr_reader :date, :archive_id, :current_version, :publication,
                :issued_version, :issued_sha256, :expected_sha256,
                :received_sha256, :note_id

    def initialize(attributes)
      attributes = attributes.transform_keys(&:to_s)
      @date = attributes["date"]
      @archive_id = attributes["archive_id"]
      @current_version = attributes["current_version"]
      @publication = attributes["publication"]
      @issued_version = attributes["issued_version"]
      @issued_sha256 = attributes["issued_sha256"]
      @expected_sha256 = attributes["expected_sha256"]
      @received_sha256 = attributes["received_sha256"]
      @note_id = attributes["note_id"]
    end

    def published?
      publication == "published"
    end

    def pending_review?
      publication == "pending_review"
    end

    def awaiting_data?
      publication == "awaiting_data"
    end

    def to_h
      {
        "date" => date,
        "archive_id" => archive_id,
        "current_version" => current_version,
        "publication" => publication,
        "issued_version" => issued_version,
        "issued_sha256" => issued_sha256,
        "expected_sha256" => expected_sha256,
        "received_sha256" => received_sha256,
        "note_id" => note_id
      }
    end
  end

  # Coordinates handover notes and data payloads for a set of transfers.
  #
  # Data is stored by content digest, so a complete payload fetched on an
  # earlier run remains usable when its note arrives later. Reuse across
  # dates is scoped to the same archive number: the same bytes under a
  # different archive number is a different subject and keeps its own state.
  #
  # State is persisted under +root+ and every note and payload keeps an
  # append-only event trail for later audit.
  class Session
    STATE_FILE = "state.json"

    def initialize(root:, clock: nil)
      @root = File.expand_path(root)
      FileUtils.mkdir_p(@root)
      @store = EvidenceStore.new(File.join(@root, "evidence"))
      @clock = clock || -> { Time.now.utc }
      @mutex = Monitor.new
    end

    def storage
      @store
    end

    # Register the handover note (P.ready). +content+ is the raw note; +note+
    # may be a HandoverNote or field hash instead.
    def receive_note(path:, content: nil, note: nil)
      handover = HandoverNote.coerce(note || content)

      with_state do |state|
        record = new_note_record(state, path, handover)
        state["notes"] << record
        item = item_for(state, handover.date, handover.archive_id)
        status, details, data_used = reconcile_note(state, item, record)
        record["status"] = status.to_s
        append_event(record, status, details, state)
        apply_note_outcome(state, item, record, status, details)

        if data_used
          newly_bound = bind_data(state, item, record, data_used,
                                  matched: status == :issued)
          refresh_data_receipt(state, data_used, item, record, status, details) if newly_bound
        end

        receipt = build_note_receipt(item, record, data_used)
        state["receipts"] << receipt.to_h
        record["receipt_id"] = receipt.id
        receipt
      end
    end

    # Register a payload from P.csv. +complete+ must be false when the data
    # connection ended before the transfer finished. Partial bytes are kept
    # only for investigation and can never satisfy a note.
    #
    # +date+ and +archive_id+ are optional; they disambiguate when several
    # subjects share the same remote file name.
    def receive_data(path:, bytes:, complete: true, declared_size: nil,
                     source: nil, date: nil, archive_id: nil)
      digest = EvidenceStore.digest(bytes)
      complete = complete ? true : false

      with_state do |state|
        record = new_data_record(state, path, digest, bytes, complete,
                                 declared_size, source)
        state["data"] << record
        note = active_note_for_path(state, record["payload_path"],
                                    date: date, archive_id: archive_id)
        status, details = reconcile_data(state, record, note)
        record["status"] = status.to_s
        append_event(record, status, details, state)

        if note && record["complete"]
          item = item_for(state, note["date"], note["archive_id"])
          if status == :issued || status == :complete_but_mismatched ||
             status == :already_issued
            bind_data(state, item, note, record,
                      matched: status == :issued && note["version"].to_i > 0)
          end
          apply_data_outcome(state, item, note, status, details)
        end

        receipt = build_data_receipt(state, record, note, status, details)
        state["receipts"] << receipt.to_h
        record["receipt_id"] = receipt.id
        receipt
      end
    end

    def receipt(id)
      state = load_state
      found = state["receipts"].find { |entry| entry["id"] == id }
      found && Receipt.new(found)
    end

    # All receipts for a (date, archive_id) pair, oldest first.
    def receipts_for(date:, archive_id:)
      state = load_state
      date = HandoverNote.normalize_date(date)
      state["receipts"].select do |entry|
        entry["date"] == date && entry["archive_id"] == archive_id.to_s
      end.map { |entry| Receipt.new(entry) }
    end

    # Auditable note disposition history. A late low-version note remains
    # visible here even when it no longer changes the current item.
    def history(date:, archive_id:)
      state = load_state
      date = HandoverNote.normalize_date(date)
      state["notes"].select do |entry|
        entry["date"] == date && entry["archive_id"] == archive_id.to_s
      end.sort_by { |entry| entry["sequence"] }.map do |entry|
        {
          "id" => entry["id"],
          "path" => entry["path"],
          "date" => entry["date"],
          "archive_id" => entry["archive_id"],
          "version" => entry["version"],
          "expected_sha256" => entry["sha256"],
          "actual_sha256" => entry["actual_sha256"],
          "status" => entry["status"],
          "status_label" => Receipt::STATUS_LABELS.fetch(
            entry["status"].to_sym, entry["status"]
          ),
          "evidence_sha256" => entry["evidence_sha256"],
          "evidence_path" => entry["evidence_path"],
          "evidence_partial" => entry["evidence_partial"],
          "received_at" => entry["received_at"],
          "events" => entry["events"]
        }
      end
    end

    def item(date:, archive_id:)
      state = load_state
      raw = raw_item(state, date, archive_id)
      raw && ItemSnapshot.new(raw)
    end

    def evidence(sha256)
      sha256 = HandoverNote.normalize_sha256(sha256)
      return nil unless @store.complete?(sha256)

      stat = @store.stat(sha256)
      {
        "sha256" => sha256,
        "path" => @store.blob_path(sha256),
        "size" => stat.size,
        "complete" => true
      }
    end

    def snapshot
      load_state
    end

    private

    def with_state
      @mutex.synchronize do
        File.open(lock_path, File::RDWR | File::CREAT, 0o644) do |lock|
          lock.flock(File::LOCK_EX)
          state = load_state
          result = yield state
          save_state(state)
          result
        end
      end
    end

    def lock_path
      File.join(@root, ".lock")
    end

    def state_path
      File.join(@root, STATE_FILE)
    end

    def load_state
      return empty_state unless File.exist?(state_path)

      parsed = JSON.parse(File.read(state_path))
      parsed["items"] ||= {}
      parsed["notes"] ||= []
      parsed["data"] ||= []
      parsed["receipts"] ||= []
      parsed
    end

    def empty_state
      {
        "version" => 1,
        "sequence" => 0,
        "items" => {},
        "notes" => [],
        "data" => [],
        "receipts" => []
      }
    end

    def save_state(state)
      temp = "#{state_path}.tmp-#{Process.pid}-#{SecureRandom.hex(4)}"
      File.write(temp, JSON.pretty_generate(state))
      File.rename(temp, state_path)
    ensure
      File.unlink(temp) if temp && File.exist?(temp)
    end

    def new_note_record(state, path, handover)
      state["sequence"] += 1
      {
        "id" => "note-#{SecureRandom.hex(8)}",
        "kind" => "note",
        "path" => path.to_s,
        "payload_path" => payload_path(path),
        "date" => handover.date,
        "archive_id" => handover.archive_id,
        "version" => handover.version,
        "sha256" => handover.sha256,
        "raw" => handover.raw,
        "received_at" => timestamp,
        "sequence" => state["sequence"],
        "status" => "pending",
        "actual_sha256" => nil,
        "evidence_sha256" => nil,
        "evidence_path" => nil,
        "evidence_partial" => false,
        "receipt_id" => nil,
        "events" => []
      }
    end

    def new_data_record(state, path, digest, bytes, complete, declared_size,
                        source)
      state["sequence"] += 1
      if complete
        stored_sha, stored_path = @store.store_complete(bytes)
        evidence_partial = false
      else
        stored_sha, stored_path = @store.store_partial(bytes, source: source)
        evidence_partial = true
      end

      {
        "id" => "data-#{SecureRandom.hex(8)}",
        "kind" => "data",
        "path" => path.to_s,
        "payload_path" => payload_path(path),
        "sha256" => digest,
        "complete" => complete,
        "size" => bytes.bytesize,
        "declared_size" => declared_size,
        "source" => source,
        "stored_sha256" => stored_sha,
        "stored_path" => stored_path,
        "evidence_partial" => evidence_partial,
        "received_at" => timestamp,
        "sequence" => state["sequence"],
        "status" => complete ? "awaiting_note" : "partial",
        "item_date" => nil,
        "item_archive_id" => nil,
        "note_id" => nil,
        "receipt_id" => nil,
        "events" => []
      }
    end

    # The handover note and the payload live at parallel names in the same
    # directory: P.ready describes P.csv. Pairing ignores transfer order.
    def payload_path(path)
      string = path.to_s
      return string if string.empty?
      return string.sub(/\.ready\z/i, ".csv") if string.match?(/\.ready\z/i)
      string
    end

    def timestamp
      @clock.call.utc.iso8601(6)
    end

    def item_for(state, date, archive_id)
      state["items"][date] ||= {}
      state["items"][date][archive_id] ||= {
        "date" => date,
        "archive_id" => archive_id,
        "current_version" => 0,
        "publication" => "awaiting_data",
        "issued_version" => nil,
        "issued_sha256" => nil,
        "issued_versions" => [],
        "expected_sha256" => nil,
        "received_sha256" => nil,
        "note_id" => nil,
        "evidence" => [],
        "updated_at" => nil
      }
    end

    def raw_item(state, date, archive_id)
      date = HandoverNote.normalize_date(date)
      state.dig("items", date, archive_id.to_s)
    end

    def reconcile_note(state, item, record)
      version = record["version"]
      current = item["current_version"].to_i
      issued_versions = item["issued_versions"] || []

      if version < current
        if issued_versions.include?(version)
          return [:already_issued, {
            "reason" => "this revision was already issued",
            "expected_sha256" => record["sha256"]
          }, nil]
        end
        previous = state["notes"].select do |entry|
          entry["date"] == record["date"] &&
            entry["archive_id"] == record["archive_id"] &&
            entry["version"] == version
        end.reject { |entry| entry["id"] == record["id"] }

        return [:stale, {
          "reason" => "revision is lower than the current revision",
          "expected_sha256" => record["sha256"],
          "current_version" => current,
          "previous_dispositions" => previous.map do |entry|
            {
              "note_id" => entry["id"],
              "status" => entry["status"],
              "actual_sha256" => entry["actual_sha256"],
              "evidence_sha256" => entry["evidence_sha256"],
              "received_at" => entry["received_at"]
            }
          end
        }, nil]
      end

      if version > current
        item["current_version"] = version
        item["expected_sha256"] = record["sha256"]
        item["received_sha256"] = nil
        item["note_id"] = record["id"]
        return evaluate_note_against_evidence(state, item, record)
      end

      if item["issued_version"] == version
        if item["issued_sha256"] == record["sha256"]
          return [:already_issued, {
            "reason" => "current revision has already been issued",
            "expected_sha256" => record["sha256"],
            "issued_sha256" => item["issued_sha256"]
          }, nil]
        end
        return [:conflicting, {
          "reason" => "same revision carries a different digest than the issued one",
          "expected_sha256" => record["sha256"],
          "issued_sha256" => item["issued_sha256"]
        }, nil]
      end

      previous = state["notes"].select do |entry|
        entry["date"] == record["date"] &&
          entry["archive_id"] == record["archive_id"] &&
          entry["version"] == version &&
          entry["id"] != record["id"]
      end
      prior_digest = previous.map { |entry| entry["sha256"] }.uniq
      if prior_digest.any? && !prior_digest.include?(record["sha256"])
        return [:conflicting, {
          "reason" => "same revision already has a different digest on record",
          "expected_sha256" => record["sha256"],
          "previous_sha256" => prior_digest
        }, nil]
      end

      item["note_id"] = record["id"]
      evaluate_note_against_evidence(state, item, record)
    end

    def evaluate_note_against_evidence(state, item, record)
      expected = record["sha256"]

      candidate = item["evidence"].find do |entry|
        entry["sha256"] == expected
      end
      if candidate
        data = find_data(state, candidate["data_id"])
        mark_evidence(record, candidate, data)
        return [:issued, {
          "reason" => "complete payload already available for this item",
          "expected_sha256" => expected,
          "actual_sha256" => expected,
          "reused" => true
        }, data]
      end

      unassociated = state["data"].select do |entry|
        entry["payload_path"] == payload_path(record["path"]) &&
          entry["complete"] &&
          entry["item_date"].nil?
      end

      latest_unassociated = unassociated.max_by { |entry| entry["sequence"] }
      if latest_unassociated
        if latest_unassociated["sha256"] == expected
          mark_evidence(record, nil, latest_unassociated)
          return [:issued, {
            "reason" => "complete payload digest matches handover note",
            "expected_sha256" => expected,
            "actual_sha256" => latest_unassociated["sha256"]
          }, latest_unassociated]
        end

        mark_evidence(record, nil, latest_unassociated)
        return [:complete_but_mismatched, {
          "reason" => "complete payload digest does not match handover note",
          "expected_sha256" => expected,
          "actual_sha256" => latest_unassociated["sha256"],
          "size" => latest_unassociated["size"]
        }, latest_unassociated]
      end

      unmatched = item["evidence"].select do |entry|
        entry["matched_version"].nil?
      end
      if unmatched.any?
        latest = unmatched.max_by { |entry| entry["sequence"] }
        data = find_data(state, latest["data_id"])
        mark_evidence(record, latest, data)
        return [:complete_but_mismatched, {
          "reason" => "complete payload digest does not match handover note",
          "expected_sha256" => expected,
          "actual_sha256" => latest["sha256"],
          "size" => latest["size"]
        }, data]
      end

      # Evidence already bound to a different archive number must not be
      # borrowed here: the same digest under another archive number is a
      # different subject and may legitimately be pending review on its own.
      # Evidence for the same archive number may be reused across dates, so a
      # payload retained yesterday can satisfy today's matching note.
      sibling = reusable_evidence(state, record)
      if sibling
        sib_item, sib_entry, sib_data = sibling
        mark_evidence(record, sib_entry, sib_data)
        return [:issued, {
          "reason" => "complete payload retained for the same archive number",
          "expected_sha256" => expected,
          "actual_sha256" => sib_entry["sha256"],
          "reused" => true,
          "source_date" => sib_item["date"]
        }, sib_data]
      end

      [:missing, {
        "reason" => "no complete payload available for this revision",
        "expected_sha256" => expected,
        "previous_issued_version" => item["issued_version"]
      }, nil]
    end

    # Look for complete evidence for the same archive number under another
    # date. Different archive numbers are never mixed, even when digests
    # happen to be identical.
    def reusable_evidence(state, record)
      expected = record["sha256"]
      state["items"].each do |date, archives|
        next if date == record["date"]
        item = archives[record["archive_id"]]
        next unless item

        entry = item["evidence"].find do |candidate|
          candidate["sha256"] == expected
        end
        next unless entry

        data = find_data(state, entry["data_id"])
        next unless data && data["complete"]

        return [item, entry, data]
      end
      nil
    end

    def mark_evidence(note_record, evidence, data)
      return unless evidence || data

      sha = evidence ? evidence["sha256"] : data["sha256"]
      path = evidence ? evidence["path"] : data["stored_path"]
      note_record["actual_sha256"] = sha
      note_record["evidence_sha256"] = sha
      note_record["evidence_path"] = path
      note_record["evidence_partial"] = false
    end

    def find_data(state, id)
      state["data"].find { |entry| entry["id"] == id }
    end

    def bind_data(state, item, note, data, matched:)
      return false unless data && data["complete"]

      newly_owned = false
      unless data["item_date"]
        data["item_date"] = item["date"]
        data["item_archive_id"] = item["archive_id"]
        data["note_id"] = note["id"]
        newly_owned = true
      end

      entry = item["evidence"].find { |candidate| candidate["data_id"] == data["id"] }
      unless entry
        entry = {
          "data_id" => data["id"],
          "sha256" => data["sha256"],
          "path" => data["stored_path"],
          "size" => data["size"],
          "sequence" => data["sequence"],
          "received_at" => data["received_at"],
          "matched_version" => nil
        }
        item["evidence"] << entry
      end

      if matched
        entry["matched_version"] = note["version"]
        data["matched_version"] ||= note["version"]
      end

      newly_owned
    end

    def apply_note_outcome(state, item, record, status, details)
      case status
      when :issued
        item["publication"] = "published"
        item["issued_version"] = record["version"]
        item["issued_sha256"] = record["sha256"]
        item["issued_versions"] ||= []
        unless item["issued_versions"].include?(record["version"])
          item["issued_versions"] << record["version"]
        end
        item["received_sha256"] = record["sha256"]
        item["expected_sha256"] = record["sha256"]
      when :complete_but_mismatched
        item["publication"] = "pending_review"
        item["expected_sha256"] = record["sha256"]
        item["received_sha256"] = record["actual_sha256"]
      when :missing
        item["publication"] = "awaiting_data"
        item["expected_sha256"] = record["sha256"]
        item["received_sha256"] = nil
      when :stale, :already_issued, :conflicting
        # A late or duplicate note must not change the current item.
      end
      item["updated_at"] = timestamp
    end

    def apply_data_outcome(state, item, note, status, details)
      if status == :complete_but_mismatched
        if item["issued_version"] == note["version"]
          details = details.merge(
            "item_unchanged" => true,
            "reason" => "issued revision is not downgraded by a later payload"
          )
        else
          item["publication"] = "pending_review"
          item["expected_sha256"] = note["sha256"]
          item["received_sha256"] = details["actual_sha256"]
          item["updated_at"] = timestamp
        end
      elsif status == :issued
        item["publication"] = "published"
        item["issued_version"] = note["version"]
        item["issued_sha256"] = note["sha256"]
        item["issued_versions"] ||= []
        unless item["issued_versions"].include?(note["version"])
          item["issued_versions"] << note["version"]
        end
        item["received_sha256"] = note["sha256"]
        item["expected_sha256"] = note["sha256"]
        item["updated_at"] = timestamp
      end
    end

    def reconcile_data(state, record, note)
      unless record["complete"]
        # A partial payload is never admitted, even when its bytes happen to
        # contain the beginning of the expected revision.
        return [:partial, {
          "reason" => "transfer ended before the payload was complete",
          "expected_sha256" => note && note["sha256"],
          "actual_sha256" => record["sha256"],
          "size" => record["size"],
          "declared_size" => record["declared_size"]
        }]
      end

      unless note
        return [:awaiting_note, {
          "reason" => "payload has no active handover note for this path"
        }]
      end

      if record["sha256"] == note["sha256"]
        item = item_for(state, note["date"], note["archive_id"])
        if item["issued_version"] == note["version"] &&
           item["issued_sha256"] == note["sha256"]
          return [:already_issued, {
            "reason" => "current revision has already been issued",
            "expected_sha256" => note["sha256"],
            "actual_sha256" => record["sha256"]
          }]
        end
        return [:issued, {
          "reason" => "complete payload digest matches handover note",
          "expected_sha256" => note["sha256"],
          "actual_sha256" => record["sha256"]
        }]
      end

      [:complete_but_mismatched, {
        "reason" => "complete payload digest does not match handover note",
        "expected_sha256" => note["sha256"],
        "actual_sha256" => record["sha256"],
        "declared_size" => record["declared_size"],
        "size" => record["size"]
      }]
    end

    def active_note_for_path(state, payload_path, date: nil, archive_id: nil)
      notes = state["notes"].select do |note|
        note["payload_path"] == payload_path.to_s &&
          note["status"] != "stale" &&
          note["status"] != "already_issued" &&
          note["status"] != "conflicting"
      end

      if date
        normalized = HandoverNote.normalize_date(date)
        notes = notes.select { |note| note["date"] == normalized }
      end
      if archive_id
        notes = notes.select { |note| note["archive_id"] == archive_id.to_s }
      end

      notes.max_by { |note| note["sequence"] }
    end

    def append_event(record, status, details, state)
      record["events"] ||= []
      record["events"] << {
        "status" => status.to_s,
        "status_label" => Receipt::STATUS_LABELS.fetch(status, status.to_s),
        "sequence" => state["sequence"],
        "at" => timestamp,
        "details" => details
      }
    end

    def build_note_receipt(item, record, evidencing_data = nil)
      Receipt.new(
        "id" => "receipt-#{SecureRandom.hex(8)}",
        "kind" => "note",
        "status" => record["status"],
        "path" => record["path"],
        "date" => record["date"],
        "archive_id" => record["archive_id"],
        "version" => record["version"],
        "expected_sha256" => record["sha256"],
        "actual_sha256" => record["actual_sha256"],
        "complete" => !%w[missing stale conflicting].include?(record["status"]),
        "size" => evidencing_data && evidencing_data["size"],
        "evidence_sha256" => record["evidence_sha256"],
        "evidence_path" => record["evidence_path"],
        "evidence_partial" => record["evidence_partial"],
        "item" => item_snapshot(item),
        "details" => record["events"].last["details"],
        "created_at" => timestamp,
        "initial_status" => record["status"]
      )
    end

    def build_data_receipt(state, record, note, status, details)
      Receipt.new(
        "id" => "receipt-#{SecureRandom.hex(8)}",
        "kind" => "data",
        "status" => status,
        "path" => record["path"],
        "date" => note && note["date"],
        "archive_id" => note && note["archive_id"],
        "version" => note && note["version"],
        "expected_sha256" => note && note["sha256"],
        "actual_sha256" => record["sha256"],
        "complete" => record["complete"],
        "size" => record["size"],
        "evidence_sha256" => record["sha256"],
        "evidence_path" => record["stored_path"],
        "evidence_partial" => record["evidence_partial"],
        "item" => note ? item_snapshot(item_for(state, note["date"], note["archive_id"])) : {},
        "details" => details,
        "created_at" => timestamp,
        "initial_status" => status
      )
    end

    # A payload may arrive before its note, so its first receipt says
    # "awaiting note". When the matching note later arrives, the original
    # receipt is finalized with the note's date, archive id and disposition,
    # while keeping the same receipt id for audit.
    def refresh_data_receipt(state, data, item, note, status, details)
      data["status"] = status.to_s
      receipt_id = data["receipt_id"]
      return unless receipt_id

      stored = state["receipts"].find { |entry| entry["id"] == receipt_id }
      return unless stored

      stored["status"] = status.to_s
      stored["status_label"] = Receipt::STATUS_LABELS.fetch(status, status.to_s)
      stored["date"] = note["date"]
      stored["archive_id"] = note["archive_id"]
      stored["version"] = note["version"]
      stored["expected_sha256"] = note["sha256"]
      stored["size"] = data["size"]
      stored["item"] = item_snapshot(item)
      stored["details"] = details
    end

    def item_snapshot(item)
      {
        "date" => item["date"],
        "archive_id" => item["archive_id"],
        "current_version" => item["current_version"],
        "publication" => item["publication"],
        "issued_version" => item["issued_version"],
        "issued_sha256" => item["issued_sha256"],
        "expected_sha256" => item["expected_sha256"],
        "received_sha256" => item["received_sha256"]
      }
    end
  end
end
