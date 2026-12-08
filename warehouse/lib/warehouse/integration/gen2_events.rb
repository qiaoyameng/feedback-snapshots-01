# frozen_string_literal: true

require_relative "../events"

module Warehouse
  # The new-format adapter. Removing this file (and gen2_schema.rb) removes
  # the whole gen2 *integration*, while signed gen2 documents stay readable.
  module Gen2Integration
    module_function

    # New JSON form. An explicit `"status": null` is a present null and
    # recorded 停用; a missing `status` inherits. Empty strings survive the
    # processor and are rejected by the non-empty constrained type.
    def gen2(raw, received_seq:)
      data = Schemas.read(Schemas.gen2_event, raw, "gen2 event")
      present = Events.key_present?(raw, "status")
      value = present ? Events.raw_value(raw, "status") : nil

      intent =
        if present && value.nil?
          "停用"
        elsif present
          data.fetch("status")
        else
          "inherit"
        end

      window = data.fetch("window")
      {
        "event_id" => data.fetch("event_id"),
        "generation" => GEN2,
        "kind" => "change",
        "slot" => data.fetch("slot_id"),
        "day" => data.fetch("effective_date"),
        "window" => [Events.minutes(window["from"]), Events.minutes(window["to"])],
        "status_intent" => intent,
        "source_seq" => data.fetch("source_seq"),
        "revision" => data.fetch("revision"),
        "received_seq" => received_seq,
        "issued_at" => data["issued_at"],
        "evidence" => {
          "schema" => "Dry::Schema.JSON",
          "status_key_present" => present,
          "raw_status" => value,
          "explicit_null" => present && value.nil?
        }
      }
    end

    # A report-only re-delivery references an already issued report cell.
    # It carries neither state nor window and must not touch the projection.
    def report_only(raw, received_seq:)
      data = Schemas.read(Schemas.report_only_event, raw, "report-only event")
      {
        "event_id" => data.fetch("event_id"),
        "generation" => GEN2,
        "kind" => "report_only",
        "slot" => data.fetch("slot_id"),
        "day" => data.fetch("effective_date"),
        "window" => nil,
        "status_intent" => "inherit",
        "source_seq" => data.fetch("source_seq"),
        "revision" => data.fetch("revision"),
        "received_seq" => received_seq,
        "origin_report_id" => data.fetch("origin_report_id"),
        "issued_at" => data["issued_at"],
        "evidence" => {
          "schema" => "Dry::Schema.JSON",
          "status_key_present" => false,
          "report_only" => true
        }
      }
    end
  end
end
