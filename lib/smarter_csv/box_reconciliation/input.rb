# frozen_string_literal: true

module SmarterCSV
  module BoxReconciliation
    class InputError < SmarterCSV::Error; end

    # Normalizes raw records into Box / Batch / Permit objects.
    #
    # Normalization is deliberately order-independent:
    #
    #   * a repeated reading of the same box carrying the same receipt number is a
    #     re-scan of one physical receipt and is collapsed to a single reading;
    #   * a formal correction carries its own correction ticket and supersedes the
    #     earlier receipt for that box, no matter which record arrived first;
    #   * contradictory readings of the same receipt raise instead of guessing.
    #
    # Display names are kept for reporting only. Matching uses +actual_spec+, so two
    # different specifications that happen to share one display abbreviation can
    # never be stitched together by name.
    class Input
      def self.normalize(boxes:, batches:, permits:, open_permits:)
        new(boxes: boxes, batches: batches, permits: permits, open_permits: open_permits).normalized
      end

      def initialize(boxes:, batches:, permits:, open_permits:)
        @boxes = boxes || []
        @batches = batches || []
        @permits = permits || []
        @open_permits = open_permits
        @warnings = []
      end

      def normalized
        normalized_boxes = normalize_boxes
        normalized_batches = normalize_batches
        normalized_permits = normalize_permits(normalized_boxes, normalized_batches)
        Normalized.new(
          boxes: normalized_boxes,
          batches: normalized_batches,
          permits: normalized_permits,
          open_permits: @open_permits,
          warnings: @warnings
        )
      end

      private

      def normalize_boxes
        records = @boxes.map { |record| box_record(record) }
        groups = {}
        records.each do |record|
          groups[[record[:station], record[:box_no]]] ||= []
          groups[[record[:station], record[:box_no]]] << record
        end

        groups.keys.sort_by { |station, box_no| [station.to_s, box_no.to_s] }.map do |station, box_no|
          collapse_box(station, box_no, groups[[station, box_no]])
        end
      end

      def box_record(record)
        box_no = required(record, :box_no)
        station = required(record, :station)
        actual_spec = required(record, :actual_spec).to_s.strip
        display_name = fetch(record, :display_name, fetch(record, :display, actual_spec)).to_s
        quantity = integer_value(fetch(record, :sealed_quantity, fetch(record, :quantity, nil)), :sealed_quantity, box_no)
        receipt_no = required(record, :receipt_no).to_s
        correction_ticket = fetch(record, :correction_ticket, fetch(record, :ticket, nil))
        supersedes = fetch(record, :supersedes, fetch(record, :corrects, nil))
        supersedes = supersedes.to_s unless supersedes.nil?

        raise InputError, "box #{box_no}: sealed quantity must be positive" unless quantity.positive?
        raise InputError, "box #{box_no}: actual_spec must not be blank" if actual_spec.empty?

        if correction_ticket && correction_ticket.to_s.strip.empty?
          raise InputError, "box #{box_no}: correction ticket must not be blank"
        end

        {
          box_no: box_no.to_s,
          station: station.to_s,
          actual_spec: actual_spec,
          display_name: display_name,
          quantity: quantity,
          receipt_no: receipt_no,
          correction_ticket: correction_ticket && correction_ticket.to_s,
          supersedes: supersedes,
          arrival: fetch(record, :arrival, nil)
        }
      end

      def collapse_box(station, box_no, records)
        scans = records.reject { |record| record[:correction_ticket] }
        corrections = records.select { |record| record[:correction_ticket] }
        validate_consistent_readings!(box_no, scans, "re-scan")

        if corrections.length > 1
          tickets = corrections.map { |record| record[:correction_ticket] }.uniq
          raise InputError, "box #{box_no}: more than one correction ticket (#{tickets.join(', ')})" if tickets.length > 1

          corrections = [corrections.max_by { |record| record[:receipt_no] }]
        end

        active = corrections.first || (scans.map { |record| record[:receipt_no] }.uniq.length == 1 ? scans.first : nil)
        if active.nil?
          receipts = scans.map { |record| record[:receipt_no] }.uniq
          raise InputError, "box #{box_no}: multiple receipts without a correction ticket (#{receipts.join(', ')})"
        end

        source_receipts = scans.map { |record| record[:receipt_no] }.uniq
        source_receipts << active[:receipt_no] unless source_receipts.include?(active[:receipt_no])
        superseded = if corrections.empty?
                       []
                     else
                       source_receipts - [active[:receipt_no]]
                     end

        Box.new(
          box_no: box_no,
          station: station,
          actual_spec: active[:actual_spec],
          display_name: active[:display_name],
          sealed_quantity: active[:quantity],
          receipt_no: active[:receipt_no],
          active_receipt_no: active[:receipt_no],
          source_receipts: source_receipts.sort,
          correction_ticket: active[:correction_ticket],
          superseded_receipts: superseded.sort
        )
      end

      def validate_consistent_readings!(box_no, records, label)
        records.group_by { |record| record[:receipt_no] }.each do |receipt_no, same_receipt|
          specs = same_receipt.map { |record| record[:actual_spec] }.uniq
          quantities = same_receipt.map { |record| record[:quantity] }.uniq
          if specs.length > 1 || quantities.length > 1
            raise InputError, "box #{box_no}: contradictory #{label} readings for receipt #{receipt_no}"
          end
        end
      end

      def normalize_batches
        records = @batches.map { |record| batch_record(record) }
        by_id = {}
        records.each do |record|
          key = [record[:station], record[:batch_id]]
          existing = by_id[key]
          if existing && existing[:actual_spec] != record[:actual_spec]
            raise InputError, "batch #{record[:batch_id]}: conflicting actual_spec at station #{record[:station]}"
          end
          if existing && existing[:pieces] != record[:pieces]
            raise InputError, "batch #{record[:batch_id]}: conflicting pieces at station #{record[:station]}"
          end

          by_id[key] ||= record
        end

        by_id.keys.sort_by { |station, batch_id| [station.to_s, batch_id.to_s] }.map do |_key|
          record = by_id[_key]
          Batch.new(
            batch_id: record[:batch_id],
            station: record[:station],
            actual_spec: record[:actual_spec],
            display_name: record[:display_name],
            pieces: record[:pieces]
          )
        end
      end

      def batch_record(record)
        batch_id = required(record, :batch_id).to_s
        station = required(record, :station).to_s
        actual_spec = required(record, :actual_spec).to_s.strip
        display_name = fetch(record, :display_name, fetch(record, :display, actual_spec)).to_s
        pieces = integer_value(fetch(record, :pieces, fetch(record, :quantity, nil)), :pieces, batch_id)

        raise InputError, "batch #{batch_id}: pieces must be positive" unless pieces.positive?
        raise InputError, "batch #{batch_id}: actual_spec must not be blank" if actual_spec.empty?

        {
          batch_id: batch_id,
          station: station,
          actual_spec: actual_spec,
          display_name: display_name,
          pieces: pieces,
          arrival: fetch(record, :arrival, nil)
        }
      end

      def normalize_permits(boxes, batches)
        box_keys = boxes.map { |box| [box.station, box.box_no] }.to_h { |key| [key, true] }
        batch_keys = batches.map { |batch| [batch.station, batch.batch_id] }.to_h { |key| [key, true] }
        seen = {}

        (@permits || []).each do |record|
          box_no = required(record, :box_no).to_s
          batch_id = required(record, :batch_id).to_s
          station = fetch(record, :station, nil)
          station = station.to_s unless station.nil?

          unless box_keys[[station, box_no]]
            candidate = boxes.find { |box| box.box_no == box_no && (station.nil? || box.station == station) }
            if candidate.nil?
              @warnings << "permit references unknown box #{box_no}; ignored"
              next
            end
            station = candidate.station
          end

          unless batch_keys[[station, batch_id]]
            candidate = batches.find { |batch| batch.batch_id == batch_id && (station.nil? || batch.station == station) }
            if candidate.nil?
              @warnings << "permit references unknown batch #{batch_id}; ignored"
              next
            end
            station = candidate.station
          end

          seen[[box_no, batch_id]] ||= Permit.new(box_no: box_no, batch_id: batch_id, station: station)
        end

        seen.keys.sort.map { |key| seen[key] }
      end

      def required(record, key)
        value = fetch(record, key, nil)
        raise InputError, "missing required field #{key}" if value.nil? || value.to_s.strip.empty?

        value
      end

      def fetch(record, key, default)
        return record[key] if record.key?(key)
        return record[key.to_s] if record.key?(key.to_s)

        default
      end

      def integer_value(value, label, id)
        return value if value.is_a?(Integer)

        text = value.to_s.strip
        raise InputError, "#{label} for #{id} must be an integer" unless text =~ /\A\d+\z/

        text.to_i
      end
    end
  end
end
