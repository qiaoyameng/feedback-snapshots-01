# frozen_string_literal: true

require "digest"
require "json"
require "time"

class CSV
  class MeasurementArchive
    # One source reading before reconciliation.
    #
    # +reading_id+ identifies the original field: station, batch, source
    # bytes, row, and column. +record_id+ also includes the frozen profile
    # and raw value. A later approved version for the same field therefore
    # adds a record without rewriting the first one.
    Reading = Struct.new(
      :reading_id,
      :record_id,
      :measurement_id,
      :ordinal,
      :station,
      :profile_digest,
      :source_path,
      :source_digest,
      :batch_id,
      :row_number,
      :line_start,
      :line_end,
      :item,
      :column,
      :unit,
      :raw,
      :decimal,
      :places,
      :declared_places,
      :grams,
      :remark,
      :measurement_version,
      :approved,
      :missing,
      keyword_init: true,
    ) do
      def source_ref
        {
          "reading_id" => reading_id,
          "record_id" => record_id,
          "measurement_id" => measurement_id,
          "station" => station,
          "path" => source_path,
          "source_digest" => source_digest,
          "batch_id" => batch_id,
          "row_number" => row_number,
          "line_start" => line_start,
          "line_end" => line_end,
          "column" => column,
          "measurement_version" => measurement_version,
          "profile_digest" => profile_digest,
        }
      end

      def effective?
        approved && !missing? && !measurement_version.to_s.empty? &&
          !unit.to_s.empty? && !declared_places.nil? && !grams.nil?
      end

      def missing?
        missing == true
      end

      def grams_pair
        grams && [grams.numerator, grams.denominator]
      end

      def to_event(receipt_key)
        {
          "kind" => "reading",
          "receipt_key" => receipt_key,
          "batch_id" => batch_id,
          "station" => station,
          "profile_digest" => profile_digest,
          "source_path" => source_path,
          "source_digest" => source_digest,
          "row_number" => row_number,
          "line_start" => line_start,
          "line_end" => line_end,
          "item" => item,
          "column" => column,
          "unit" => unit,
          "raw" => raw,
          "decimal" => decimal,
          "places" => places,
          "declared_places" => declared_places,
          "grams" => grams_pair,
          "remark" => remark,
          "measurement_version" => measurement_version,
          "approved" => approved,
          "missing" => missing,
          "reading_id" => reading_id,
          "record_id" => record_id,
          "measurement_id" => measurement_id,
        }
      end
    end

    # A reconciled item. It contains all readings for that item, including
    # equivalent representations (for example kg and g on one row) and
    # independent source rows from either station.
    class Group
      attr_reader :item, :field, :readings, :measurements

      def initialize(item:, field:, readings:)
        @item = item
        @field = field
        @readings = readings
        @measurements = readings.group_by(&:measurement_id).values
      end

      # A field is pending when no approved record can settle it, or when
      # its original unit/scale cannot be verified, even if a provisional
      # value happens to exist. A missing-only field is missing, not pending.
      def pending?
        fields.any? do |records|
          next false if records.all?(&:missing)
          next false if records.any?(&:effective?)

          true
        end
      end

      # True when some field has neither an approved record nor a missing
      # record. In that case the disagreement cannot yet be called real.
      def unverified?
        pending?
      end

      def blockers
        fields.each_with_object([]) do |records, result|
          next if records.all?(&:missing)
          next if records.any?(&:effective?)

          record = records.reject(&:missing?).first || records.first
          result << {
            "code" => "unverified_conditions",
            "message" => "no approved measurement version and scale for this field",
            "reading_id" => record.reading_id,
            "raw" => record.raw,
          }
        end
      end

      def effective_readings
        selected_records
      end

      def measurement_grams
        selected_records.group_by(&:measurement_id).values.map do |records|
          records.map(&:grams).uniq
        end
      end

      # Each measurement must first agree with itself across equivalent
      # representations. Only then can a disagreement between measurements
      # be called a real conflict.
      def conflicted?
        measurement_grams.any? { |values| values.size > 1 } ||
          measurement_grams.map { |values| values.first }.uniq.size > 1
      end

      def missing?
        readings.all?(&:missing?)
      end

      def status
        return "pending" if pending?
        return "missing" if readings.empty? || missing?
        return "conflict" if conflicted?
        "resolved"
      end

      def grams
        return nil unless status == "resolved"
        measurement_grams.map { |values| values.first }.uniq.first
      end

      def evidence
        result = readings.map do |reading|
          role =
            if reading.missing?
              "missing"
            elsif reading.effective?
              "measurement"
            else
              "provisional"
            end
          entry = {
            "role" => role,
            "reading_id" => reading.reading_id,
            "record_id" => reading.record_id,
            "measurement_id" => reading.measurement_id,
            "ordinal" => reading.ordinal,
            "source" => reading.source_ref,
            "raw" => reading.raw,
            "decimal" => reading.decimal,
            "unit" => reading.unit,
            "places" => reading.places,
            "declared_places" => reading.declared_places,
            "grams" => reading.grams_pair,
            "remark" => reading.remark,
            "approved" => reading.approved,
            "missing" => reading.missing?,
          }
          entry["equivalent_group"] = true if equivalent_reading?(reading)
          entry
        end

        if conflicted?
          result << {
            "role" => "conflict",
            "measurement_groups" => measurement_grams.map do |values|
              values.map do |grams|
                {
                  "grams" => [grams.numerator, grams.denominator],
                  "exact" => Decimal.format_exact(grams),
                }
              end
            end,
          }
        end
        result
      end

      def field_records
        fields
      end

      private

      def fields
        @fields ||= readings.group_by(&:reading_id).values
      end

      # The earliest effective record for each original field is the
      # archiving authority. Later approved versions stay as evidence but do
      # not move the first archived value or provenance.
      def selected_records
        @selected_records ||= fields.filter_map do |records|
          records.select(&:effective?).min_by(&:ordinal)
        end
      end

      def equivalent_reading?(reading)
        reading.measurement_id &&
          selected_records.any? do |record|
            record != reading &&
              record.measurement_id == reading.measurement_id &&
              record.grams == reading.grams
          end
      end
    end

    attr_reader :store

    def self.open(root, profiles)
      new(Store.new(root), profiles)
    end

    def initialize(store, profiles)
      @store = store
      @profiles = normalize_profiles(profiles)
      @snapshot = nil
    end

    def profile(id)
      @profiles[id] or raise ProfileError, "unknown station profile #{id.inspect}"
    end

    # Records one station CSV.
    #
    # The profile is frozen into the receipt. Re-sending the same station,
    # batch, bytes, and profile is a no-op. Sending the same batch under a
    # later approved profile adds evidence without changing the first record.
    def ingest(path, profile_id, batch_id: nil)
      loaded = profile(profile_id)
      source = File.open(path, "r:bom|utf-8") { |file| file.read }
      source_digest = Digest::SHA256.hexdigest(source)
      batch_id ||= "#{loaded.id}-#{source_digest[0, 12]}"
      receipt_key = [loaded.id, batch_id, source_digest, loaded.digest].join("\0")

      existing = receipts.find { |receipt| receipt["receipt_key"] == receipt_key }
      return existing if existing

      readings = parse_readings(path, source, source_digest, loaded, batch_id)
      receipt = {
        "kind" => "receipt",
        "receipt_key" => receipt_key,
        "batch_id" => batch_id,
        "station" => loaded.id,
        "profile" => loaded.to_snapshot,
        "source_path" => File.expand_path(path),
        "source_digest" => source_digest,
        "readings_count" => readings.size,
        "recorded_at" => timestamp,
      }
      @store.append_many([receipt] + readings.map { |reading| reading.to_event(receipt_key) })

      @snapshot = nil
      refresh
      receipt
    end

    def receipts
      @store.events.select { |event| event["kind"] == "receipt" }
    end

    def publications
      @store.events.select { |event| event["kind"] == "publication" }
    end

    def snapshot
      @snapshot ||= build_snapshot(write: true)
    end

    # Recomputes everything from the journal without rewriting derived
    # outputs. This is the archive counter's re-open check.
    def reopen
      stored = @store.read_output("snapshot")
      fresh = build_snapshot(write: false)
      archive_csv = @store.read_csv_export("archive")

      checks = {
        "journal" => { "ok" => File.file?(@store.journal_path),
                       "events" => @store.events.size,
                       "path" => @store.journal_path },
        "snapshot" => {
          "ok" => stored && stored["state_digest"] == fresh["state_digest"],
          "stored_digest" => stored && stored["state_digest"],
          "fresh_digest" => fresh["state_digest"],
        },
        "totals" => { "ok" => stored && stored["totals"] == fresh["totals"] },
        "archive_csv" => {
          "ok" => !archive_csv.nil?,
          "rows" => archive_csv ? archive_csv.size : 0,
        },
      }

      {
        "schema" => SCHEMA_VERSION,
        "journal_path" => @store.journal_path,
        "state_digest" => fresh["state_digest"],
        "totals" => fresh["totals"],
        "groups" => fresh["groups"],
        "receipts" => fresh["receipts"],
        "publications" => fresh["publications"],
        "checks" => checks,
        "ok" => checks.values.all? { |check| check["ok"] },
      }
    end

    # Creates a formal return for one station. Groups that are not resolved
    # stay in the archive with their original evidence and are not sent.
    # Groups whose exact gram value cannot be written at that station's
    # declared precision are also withheld.
    def publish_to(station_id, batch_id: nil)
      destination = profile(station_id)
      state = snapshot
      groups = build_groups_from_snapshot(state["groups"])

      batch_id ||= "pub-#{station_id}-#{state['state_digest'][0, 12]}"
      existing = publications.find do |publication|
        publication["station"] == station_id &&
          publication["batch_id"] == batch_id
      end
      return existing if existing

      rows = []
      excluded = []
      groups.each do |group|
        decision = destination_decision(destination, group)
        if decision["status"] == "reopenable"
          rows << publication_row(group, decision, destination, batch_id,
                                  state["state_digest"])
        else
          excluded << {
            "item" => group.item,
            "status" => group.status,
            "reason" => decision["reason"],
            "evidence" => group.evidence,
          }
        end
      end

      publication = {
        "kind" => "publication",
        "batch_id" => batch_id,
        "station" => station_id,
        "profile" => destination.to_snapshot,
        "groups_digest" => state["state_digest"],
        "rows" => rows,
        "excluded" => excluded,
        "published_at" => timestamp,
      }
      # Write derived files before journaling the publication. If the journal
      # write fails, the publication is not considered issued; if the journal
      # succeeds, the derived files are already in place.
      @store.write_output(
        "publication-#{station_id}-#{batch_id}",
        publication,
      )
      @store.write_csv(
        "publication-#{station_id}-#{batch_id}",
        publication["rows"].map do |row|
          {
            row["item_column"] => row["item"],
            row["return_column"] => row["returned_value"],
            "exact_grams" => JSON.generate(row["exact_grams"]),
            "measurement_version" => row["measurement_version"],
            "source_station" => row["source_station"],
            "source_batch_id" => row["source_batch_id"],
            "source_raw" => row["source_raw"],
            "source_unit" => row["source_unit"],
            "sources" => JSON.generate(row["sources"]),
          }
        end,
      )
      @store.append(publication)
      @snapshot = nil
      publication
    end

    # Re-opens a formal publication and resolves every row to its original
    # field, original raw text, and first and approved versions.
    def trace_publication(station_id, batch_id: nil)
      publication =
        if batch_id
          publications.find do |candidate|
            candidate["station"] == station_id &&
              candidate["batch_id"] == batch_id
          end
        else
          publications.reverse.find { |candidate| candidate["station"] == station_id }
        end
      raise ArchiveError, "no publication for #{station_id.inspect}" unless publication

      {
        "publication" => publication,
        "rows" => publication["rows"].map do |row|
          {
            "row" => row,
            "first_archived" => row["sources"].select { |source| source["first_archived"] },
            "approved_sources" => row["sources"].select { |source| source["approved"] },
            "sources" => row["sources"],
          }
        end,
      }
    end

    # Reports the exact items and publication outputs touched by a batch,
    # and recalculates the archive totals from the journal.
    def impact(batch_id)
      readings = @store.events.select do |event|
        event["kind"] == "reading" && event["batch_id"] == batch_id
      end
      items = readings.map { |reading| reading["item"] }.uniq.sort
      groups = snapshot["groups"].select { |group| items.include?(group["item"]) }
      affected = publications.select do |publication|
        publication["rows"].any? { |row| items.include?(row["item"]) }
      end

      changed = affected.flat_map do |publication|
        destination = profile(publication["station"])
        publication["rows"].select { |row| items.include?(row["item"]) }.map do |row|
          group_record = groups.find { |group| group["item"] == row["item"] }
          group = group_record && build_groups_from_snapshot([group_record]).first
          decision = group && destination_decision(destination, group)
          {
            "station" => publication["station"],
            "publication_batch_id" => publication["batch_id"],
            "item" => row["item"],
            "old_returned_value" => row["returned_value"],
            "old_returned_unit" => row["returned_unit"],
            "current_status" => group ? group.status : "missing",
            "current_decision" => decision,
            "changed" => decision.nil? || decision["status"] != "reopenable" ||
              decision["value"] != row["returned_value"] ||
              decision["unit"] != row["returned_unit"],
          }
        end
      end

      {
        "batch_id" => batch_id,
        "readings" => readings,
        "items" => items,
        "groups" => groups,
        "affected_publications" => affected.map do |publication|
          {
            "station" => publication["station"],
            "batch_id" => publication["batch_id"],
            "published_at" => publication["published_at"],
          }
        end,
        "changed_outputs" => changed,
        "totals" => snapshot["totals"],
      }
    end

    private

    def normalize_profiles(profiles)
      if profiles.is_a?(Array)
        profiles = profiles.each_with_object({}) { |entry, hash| hash[entry.id] = entry }
      end
      unless profiles.is_a?(Hash) && !profiles.empty?
        raise ProfileError, "at least one station profile is required"
      end
      profiles.each_with_object({}) do |(key, value), result|
        loaded = Profile.load(value)
        id = key.to_s
        unless id == loaded.id
          raise ProfileError,
                "profile key #{id.inspect} does not match profile id " \
                "#{loaded.id.inspect}"
        end
        result[id] = loaded
      end
    end

    def parse_readings(path, source, source_digest, profile, batch_id)
      csv = CSV.new(source, headers: true, liberal_parsing: false)
      required = profile.columns.values + [profile.item_column]
      readings = []
      previous_line = 1
      csv.each.with_index(1) do |row, row_number|
        physical_lines = row_physical_line_count(csv.line)
        line_start = previous_line + 1
        line_end = line_start + physical_lines - 1
        previous_line = line_end

        missing_headers = required - row.headers
        unless missing_headers.empty?
          raise ArchiveError,
                "#{path}:#{line_start}: missing column(s) " \
                "#{missing_headers.map(&:inspect).join(', ')}"
        end

        item = row[profile.item_column]
        if item.nil? || item.to_s.strip.empty?
          raise ArchiveError,
                "#{path}:#{line_start}: missing item in column " \
                "#{profile.item_column.inspect}"
        end
        item = item.to_s
        remark = profile.remark_column && row[profile.remark_column]
        measurement_id = Digest::SHA256.hexdigest(
          [profile.id, batch_id, source_digest, row_number].join("\0")
        )

        blank_units = profile.units.select do |unit|
          raw = row[profile.column_for(unit)]
          raw.nil? || raw.to_s.empty?
        end
        row_is_missing = blank_units.size == profile.units.size

        profile.units.each do |unit|
          column = profile.column_for(unit)
          raw = row[column]
          blank = raw.nil? || raw.to_s.empty?
          next if blank && !row_is_missing

          missing = blank
          raw_text = missing ? nil : raw.to_s
          declared_places = profile.places_for(unit)

          decimal = nil
          places = nil
          grams = nil
          unless missing
            decimal = Decimal.parse(
              raw_text.strip,
              mark: profile.mark_for(unit),
              places: declared_places,
            )
            if decimal.nil?
              raise ArchiveError,
                    "#{path}:#{line_start}: column #{column.inspect} value " \
                    "#{raw_text.inspect} is not a valid decimal for station " \
                    "#{profile.id.inspect} (decimal mark " \
                    "#{profile.mark_for(unit).inspect}, declared places " \
                    "#{declared_places.inspect})"
            end
            places = decimal.places
            grams = decimal.to_r * profile.grams_per_display_unit(unit)
          end

          reading_id = Digest::SHA256.hexdigest(
            [profile.id, batch_id, source_digest, row_number, column].join("\0")
          )
          record_id = Digest::SHA256.hexdigest(
            [reading_id, profile.digest, raw_text.to_s,
             profile.version.to_s, missing ? "missing" : ""].join("\0")
          )
          readings << Reading.new(
            reading_id: reading_id,
            record_id: record_id,
            measurement_id: measurement_id,
            ordinal: nil,
            station: profile.id,
            profile_digest: profile.digest,
            source_path: File.expand_path(path),
            source_digest: source_digest,
            batch_id: batch_id,
            row_number: row_number,
            line_start: line_start,
            line_end: line_end,
            item: item,
            column: column,
            unit: unit,
            raw: raw_text,
            decimal: decimal && decimal.canonical,
            places: places,
            declared_places: declared_places,
            grams: grams,
            remark: remark,
            measurement_version: profile.version,
            approved: profile.approved?,
            missing: missing,
          )
        end
      end
      readings
    end

    def row_physical_line_count(raw_line)
      return 1 if raw_line.nil?
      count = raw_line.count("\n")
      count = 1 if count.zero?
      count
    end

    def build_snapshot(write:)
      events = @store.events
      receipts = events.select { |event| event["kind"] == "receipt" }
      reading_events = events.select { |event| event["kind"] == "reading" }
      publications = events.select { |event| event["kind"] == "publication" }

      readings = reading_events.each_with_index.map do |event, index|
        record_to_reading(event, index + 1)
      end
      first_records = readings.group_by(&:reading_id).each_with_object({}) do |(id, records), hash|
        hash[id] = records.min_by(&:ordinal)
      end

      groups = group_readings(readings)
      rendered_groups = groups.map { |group| serialize_group(group, first_records) }

      state_digest = Digest::SHA256.hexdigest(JSON.generate({
        "receipts" => receipts.map { |receipt| receipt["receipt_key"] }.sort,
        "groups" => rendered_groups,
      }))

      payload = {
        "schema" => SCHEMA_VERSION,
        "state_digest" => state_digest,
        "receipts" => receipts,
        "groups" => rendered_groups,
        "publications" => publications,
        "pending" => rendered_groups.select { |group| group["status"] == "pending" },
        "conflicts" => rendered_groups.select { |group| group["status"] == "conflict" },
        "missing" => rendered_groups.select { |group| group["status"] == "missing" },
        "resolved" => rendered_groups.select { |group| group["status"] == "resolved" },
        "totals" => totals_for(rendered_groups),
      }

      if write
        @store.write_output("snapshot", payload)
        @store.write_csv("archive", archive_csv_rows(rendered_groups))
      end
      payload
    end

    def record_to_reading(event, ordinal)
      grams = event["grams"]
      Reading.new(
        reading_id: event["reading_id"],
        record_id: event["record_id"],
        measurement_id: event["measurement_id"],
        ordinal: ordinal,
        station: event["station"],
        profile_digest: event["profile_digest"],
        source_path: event["source_path"],
        source_digest: event["source_digest"],
        batch_id: event["batch_id"],
        row_number: event["row_number"],
        line_start: event["line_start"],
        line_end: event["line_end"],
        item: event["item"],
        column: event["column"],
        unit: event["unit"],
        raw: event["raw"],
        decimal: event["decimal"],
        places: event["places"],
        declared_places: event["declared_places"],
        grams: grams && Rational(grams[0], grams[1]),
        remark: event["remark"],
        measurement_version: event["measurement_version"],
        approved: event["approved"],
        missing: event["missing"] == true,
      )
    end

    def group_readings(readings)
      readings.group_by(&:item).sort_by { |item, _records| item }.map do |item, records|
        Group.new(item: item, field: "mass", readings: records)
      end
    end

    def serialize_group(group, first_records)
      {
        "item" => group.item,
        "field" => group.field,
        "status" => group.status,
        "blockers" => group.blockers,
        "measurements" => group.measurements.map do |records|
          {
            "measurement_id" => records.first.measurement_id,
            "readings" => records.map(&:reading_id),
          }
        end,
        "evidence" => group.evidence.map do |entry|
          first = first_records[entry["reading_id"]]
          entry.merge(
            "first_record_id" => first && first.record_id,
            "first_archived" => first && first.record_id == entry["record_id"],
          )
        end,
        "grams" => group.grams && {
          "exact" => Decimal.format_exact(group.grams),
          "pair" => [group.grams.numerator, group.grams.denominator],
        },
      }
    end

    def totals_for(groups)
      resolved = groups.select { |group| group["status"] == "resolved" }
      total = resolved.inject(Rational(0)) do |sum, group|
        sum + Rational(group["grams"]["pair"][0], group["grams"]["pair"][1])
      end
      {
        "resolved" => {
          "count" => resolved.size,
          "grams_exact" => Decimal.format_exact(total),
          "items" => resolved.map do |group|
            {
              "item" => group["item"],
              "grams_exact" => group["grams"]["exact"],
              "grams" => group["grams"]["pair"],
            }
          end,
        },
        "conflict" => {
          "count" => groups.count { |group| group["status"] == "conflict" },
          "items" => groups.select { |group| group["status"] == "conflict" }.map do |group|
            { "item" => group["item"], "evidence" => group["evidence"] }
          end,
        },
        "pending" => {
          "count" => groups.count { |group| group["status"] == "pending" },
          "items" => groups.select { |group| group["status"] == "pending" }.map do |group|
            { "item" => group["item"], "evidence" => group["evidence"] }
          end,
        },
        "missing" => {
          "count" => groups.count { |group| group["status"] == "missing" },
          "items" => groups.select { |group| group["status"] == "missing" }.map do |group|
            { "item" => group["item"], "evidence" => group["evidence"] }
          end,
        },
      }
    end

    def build_groups_from_snapshot(serialized_groups)
      serialized_groups.map do |group|
        readings = group["evidence"].map do |entry|
          source = entry["source"]
          next nil unless source
          grams = entry["grams"] && Rational(entry["grams"][0], entry["grams"][1])
          Reading.new(
            reading_id: entry["reading_id"],
            record_id: entry["record_id"],
            measurement_id: entry["measurement_id"],
            ordinal: entry["ordinal"],
            station: source["station"],
            profile_digest: source["profile_digest"],
            source_path: source["path"],
            source_digest: source["source_digest"],
            batch_id: source["batch_id"],
            row_number: source["row_number"],
            line_start: source["line_start"],
            line_end: source["line_end"],
            item: group["item"],
            column: source["column"],
            unit: entry["unit"],
            raw: entry["raw"],
            decimal: entry["decimal"],
            places: entry["places"],
            declared_places: entry["declared_places"],
            grams: grams,
            remark: entry["remark"],
            measurement_version: source["measurement_version"],
            approved: entry["approved"],
            missing: entry["role"] == "missing",
          )
        end.compact
        Group.new(item: group["item"], field: group["field"], readings: readings)
      end
    end

    def destination_decision(destination, group)
      unless group.status == "resolved"
        return { "status" => "withheld", "reason" => group.status }
      end

      grams = group.grams
      unit = destination.output_unit
      factor = destination.grams_per_display_unit(unit)
      display = grams / factor
      places = destination.write_places_for(unit)

      unless Decimal.exact?(display, places)
        return {
          "status" => "withheld",
          "reason" => "not_representable_at_station_precision",
          "grams" => [grams.numerator, grams.denominator],
          "unit" => unit,
          "places" => places,
        }
      end

      {
        "status" => "reopenable",
        "grams" => [grams.numerator, grams.denominator],
        "value" => Decimal.format_rational(display, places,
                                            mark: destination.mark_for(unit)),
        "canonical_value" => Decimal.format_rational(display, places),
        "unit" => unit,
        "places" => places,
      }
    end

    def publication_row(group, decision, destination, batch_id, groups_digest)
      effective = group.effective_readings
      sources = []
      group.readings.each do |reading|
        next unless reading.effective? || reading.missing?
        first = group.readings.select do |candidate|
          candidate.reading_id == reading.reading_id
        end.min_by(&:ordinal)
        sources << reading.source_ref.merge(
          "unit" => reading.unit,
          "raw" => reading.raw,
          "decimal" => reading.decimal,
          "places" => reading.places,
          "declared_places" => reading.declared_places,
          "grams" => reading.grams_pair,
          "approved" => reading.approved,
          "missing" => reading.missing?,
          "first_archived" => first && first.record_id == reading.record_id,
        )
      end

      primary = effective.first || group.readings.first
      {
        "item" => group.item,
        "status" => group.status,
        "exact_grams" => decision["grams"],
        "grams_exact" => Decimal.format_exact(Rational(decision["grams"][0],
                                                       decision["grams"][1])),
        "returned_value" => decision["value"],
        "returned_unit" => decision["unit"],
        "decimal_places" => decision["places"],
        "returned_decimal_mark" => destination.mark_for(decision["unit"]),
        "return_column" => destination.column_for(decision["unit"]),
        "item_column" => destination.item_column,
        "source_station" => primary.station,
        "source_batch_id" => primary.batch_id,
        "source_path" => primary.source_path,
        "source_digest" => primary.source_digest,
        "source_row" => primary.row_number,
        "source_line_start" => primary.line_start,
        "source_line_end" => primary.line_end,
        "source_column" => primary.column,
        "source_raw" => primary.raw,
        "source_unit" => primary.unit,
        "source_decimal" => primary.decimal,
        "source_places" => primary.places,
        "source_declared_places" => primary.declared_places,
        "measurement_version" => primary.measurement_version,
        "sources" => sources,
        "sources_json" => JSON.generate(sources),
        "groups_digest" => groups_digest,
        "publication_batch_id" => batch_id,
      }
    end

    def archive_csv_rows(groups)
      rows = []
      groups.each do |group|
        group["evidence"].each do |entry|
          source = entry["source"]
          next if source.nil?
          rows << {
            "item" => group["item"],
            "field" => group["field"],
            "status" => group["status"],
            "role" => entry["role"],
            "reading_id" => entry["reading_id"],
            "record_id" => entry["record_id"],
            "first_record_id" => entry["first_record_id"],
            "first_archived" => entry["first_archived"],
            "station" => source["station"],
            "source_path" => source["path"],
            "source_digest" => source["source_digest"],
            "batch_id" => source["batch_id"],
            "source_row" => source["row_number"],
            "line_start" => source["line_start"],
            "line_end" => source["line_end"],
            "column" => source["column"],
            "measurement_version" => source["measurement_version"],
            "profile_digest" => source["profile_digest"],
            "raw" => entry["raw"],
            "decimal" => entry["decimal"],
            "unit" => entry["unit"],
            "places" => entry["places"],
            "declared_places" => entry["declared_places"],
            "grams" => entry["grams"] && Decimal.format_exact(
              Rational(entry["grams"][0], entry["grams"][1]),
            ),
            "remark" => entry["remark"],
            "approved" => entry["approved"],
          }
        end
      end
      rows
    end

    def refresh
      @snapshot = nil
      snapshot
    end

    def timestamp
      Time.now.utc.iso8601(6)
    end
  end
end
