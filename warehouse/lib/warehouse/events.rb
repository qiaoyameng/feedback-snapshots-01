# frozen_string_literal: true

require_relative "schemas"

module Warehouse
  # Canonical representation of one accepted source event, plus the raw
  # evidence needed to explain how a blank / null / missing status was read.
  module Events
    module_function

    def key_present?(raw, name)
      raw.key?(name) || raw.key?(name.to_sym)
    end

    def raw_value(raw, name)
      if raw.key?(name)
        raw[name]
      else
        raw[name.to_sym]
      end
    end

    def minutes(value)
      return nil if value.nil?
      return 1440 if value == "24:00"

      hour, minute = value.split(":").map(&:to_i)
      (hour * 60) + minute
    end

    # Old Params form. `state=""` is filtered to a present nil key, which
    # recorded 待核. A missing `state` means "沿用" (inherit).
    def gen1(raw, received_seq:)
      data = Schemas.read(Schemas.gen1_event, raw, "gen1 event")
      present = key_present?(raw, "state")
      value = present ? raw_value(raw, "state") : nil

      intent =
        if present && value.to_s.empty?
          "待核"
        elsif present
          data.fetch("state")
        else
          "inherit"
        end

      {
        "event_id" => data.fetch("event_id"),
        "generation" => GEN1,
        "kind" => "change",
        "slot" => data.fetch("slot"),
        "day" => data.fetch("day"),
        "window" => [minutes(data["begin"]), minutes(data["end"])],
        "status_intent" => intent,
        "source_seq" => data.fetch("source_seq"),
        "revision" => data.fetch("revision"),
        "received_seq" => received_seq,
        "issued_at" => data["issued_at"],
        "evidence" => {
          "schema" => "Dry::Schema.Params",
          "status_key_present" => present,
          "raw_status" => value.nil? ? nil : value.to_s,
          "empty_string_filtered" => present && value.to_s.empty?
        }
      }
    end

    # A withdrawal covers only a time window and an explicit slot / generation
    # set. Anything outside that range keeps its already-issued meaning.
    def withdrawal(raw, received_seq:)
      data = Schemas.read(Schemas.withdrawal, raw, "withdrawal")
      {
        "event_id" => data.fetch("withdrawal_id"),
        "kind" => "withdrawal",
        "generation" => "both",
        "slots" => data.fetch("slots").uniq,
        "day" => data.fetch("day"),
        "window" => [minutes(data.fetch("from")), minutes(data.fetch("to"))],
        "target_event_ids" => data.fetch("target_event_ids") { [] },
        "generations" => data.fetch("generations") { GENERATIONS },
        "source_seq" => data.fetch("source_seq"),
        "received_seq" => received_seq,
        "issued_at" => data.fetch("signed_at"),
        "reason" => data.fetch("reason"),
        "evidence" => {"schema" => "Dry::Schema.JSON"}
      }
    end
  end
end
