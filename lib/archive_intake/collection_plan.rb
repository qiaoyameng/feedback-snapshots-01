# frozen_string_literal: true

module ArchiveIntake
  # Decides, per remote directory, when to fetch the payload and when to wait
  # for the handover note. P.csv and P.ready may appear in either order and
  # SIZE is not offered everywhere, so completeness is judged from the
  # transfer itself and from the handover note rather than directory metadata.
  class CollectionPlan
    Entry = Struct.new(
      :name,
      :kind,
      :size,
      :note,
      :note_state,
      :data_state,
      :action,
      keyword_init: true
    ) do
      def payload?
        kind == :payload
      end

      def note?
        kind == :note
      end

      def downloadable?
        action == :download
      end

      def ambiguous?
        action == :ambiguous
      end

      def to_h
        {
          "name" => name,
          "kind" => kind.to_s,
          "size" => size,
          "note_state" => note_state,
          "data_state" => data_state,
          "action" => action.to_s,
          "date" => note && note.date,
          "archive_id" => note && note.archive_id,
          "version" => note && note.version,
          "sha256" => note && note.sha256
        }
      end
    end

    def self.build(listing:, known_digests: [], session: nil,
                   date: nil, archive_id: nil)
      notes = {}
      listing.each do |row|
        name = row[:name] || row["name"]
        next unless classify(name) == :note

        (notes[name] ||= []) << note_snapshot(row)
      end

      entries = []
      names = listing.map { |row| row[:name] || row["name"] }
                   .select { |name| classify(name) != :other }
                   .uniq.sort

      names.each do |name|
        if classify(name) == :note
          candidates = notes[name] || []
          matching = candidates.select do |snapshot|
            select_note?(snapshot[:note], date, archive_id)
          end
          chosen = matching.first || candidates.first
          note = chosen && chosen[:note]
          ambiguity = matching.length > 1 || (candidates.length > 1 && matching.empty?)
          entries << Entry.new(
            name: name,
            kind: :note,
            size: chosen && chosen[:size],
            note: note,
            note_state: chosen ? chosen[:state] : :absent,
            data_state: data_state_for(name, known_digests, session, note),
            action: ambiguity ? :ambiguous : action_for_note(chosen, session)
          )
        else
          note_path = note_counterpart(name)
          sibling_notes = notes[note_path] || []
          entry_note = note_for_path(notes, note_path, date, archive_id)
          matching_notes = sibling_notes.select do |snapshot|
            select_note?(snapshot[:note], date, archive_id)
          end
          ambiguity = matching_notes.length > 1 ||
            (matching_notes.length.zero? && sibling_notes.length > 1)
          entries << Entry.new(
            name: name,
            kind: :payload,
            size: size_of(payload_row_for(listing, name)),
            note: entry_note,
            note_state: entry_note ? :available : :absent,
            data_state: data_state_for(note_path, known_digests, session,
                                       entry_note),
            action: ambiguity ? :ambiguous :
              action_for_payload(name, entry_note, known_digests, session)
          )
        end
      end

      entries.sort_by(&:name)
    end

    def self.select_note?(note, date, archive_id)
      return false unless note
      return false if date && note.respond_to?(:date) &&
        note.date != HandoverNote.normalize_date(date)
      return false if archive_id && note.respond_to?(:archive_id) &&
        note.archive_id != archive_id.to_s
      true
    end

    def self.classify(name)
      base = File.basename(name.to_s)
      return :note if base.match?(/\.ready\z/i)
      return :payload if base.match?(/\.csv\z/i)
      :other
    end

    def self.note_counterpart(payload_name)
      dirname = File.dirname(payload_name.to_s)
      base = File.basename(payload_name.to_s).sub(/\.csv\z/i, ".ready")
      dirname == "." ? base : File.join(dirname, base)
    end

    def self.payload_row_for(listing, name)
      listing.find { |row| (row[:name] || row["name"]) == name }
    end

    def self.size_of(row)
      row && (row[:size] || row["size"])
    end

    def self.note_for_path(notes, path, date = nil, archive_id = nil)
      return nil unless path

      candidates = notes[path] || []
      candidates.each do |snapshot|
        return snapshot[:note] if select_note?(snapshot[:note], date, archive_id) &&
          snapshot[:note]
      end

      basename = File.basename(path)
      notes.each do |name, snapshots|
        next unless File.basename(name) == basename
        snapshots.each do |snapshot|
          return snapshot[:note] if snapshot[:note] &&
            select_note?(snapshot[:note], date, archive_id)
        end
      end
      nil
    end

    def self.note_snapshot(row)
      note = row[:note]
      { note: note, state: note ? :available : :absent,
        size: row[:size] || row["size"] }
    end

    def self.data_state_for(note_name, known_digests, session, note)
      return :absent unless note
      if session && note.respond_to?(:sha256)
        return :complete if session.storage.complete?(note.sha256)
      end
      if known_digests && note.respond_to?(:sha256) &&
         known_digests.include?(note.sha256)
        :complete
      else
        :unknown
      end
    end

    def self.action_for_note(note_row, session)
      return :wait_for_note unless note_row && note_row[:note]
      session ? :register_note : :wait_for_note
    end

    def self.action_for_payload(name, note, known_digests, session)
      return :download unless note
      return :reuse if session && note.respond_to?(:sha256) &&
        session.storage.complete?(note.sha256)
      return :verify_digest if known_digests && note.respond_to?(:sha256) &&
        known_digests.include?(note.sha256)
      :download
    end

    def self.fetch_plan(listing:, already_fetched: [])
      fetched = already_fetched.map { |row| row[:name] || row["name"] }
      listing.select do |row|
        name = row[:name] || row["name"]
        next false if fetched.include?(name)

        case classify(name)
        when :note
          true
        when :payload
          true
        else
          false
        end
      end.map do |row|
        name = row[:name] || row["name"]
        klass = classify(name)
        size = row[:size] || row["size"]
        if size.nil? || size.zero?
          { name: name, kind: klass.to_s, size: nil,
            strategy: "unknown-size: stream and verify digest" }
        else
          { name: name, kind: klass.to_s, size: size,
            strategy: "expected-size: verify size and digest" }
        end
      end
    end
  end
end
