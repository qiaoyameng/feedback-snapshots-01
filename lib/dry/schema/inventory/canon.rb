# frozen_string_literal: true

require "bigdecimal"
require "date"
require "digest"
require "json"

module Dry
  module Schema
    module Inventory
      # Canonical decimal, date, unit and hash helpers.
      #
      # Every persisted payload, derived amount and replay comparison goes
      # through this module so numbers never depend on whether they arrived as
      # JSON numbers or parameter strings.
      #
      # @api private
      module Canon
        UNIT_ALIASES = {
          "kg" => "kg",
          "kgs" => "kg",
          "kilogram" => "kg",
          "kilograms" => "kg",
          "公斤" => "kg",
          "carton" => "carton",
          "cartons" => "carton",
          "ctn" => "carton",
          "case" => "carton",
          "cases" => "carton",
          "box" => "carton",
          "boxes" => "carton",
          "箱" => "carton",
          "整箱" => "carton"
        }.freeze

        LEGACY_FORM = "legacy_counter"
        NEW_FORM = "new_form"
        FORMS = [LEGACY_FORM, NEW_FORM].freeze
        WILDCARD = "*"

        module_function

        # Unit field state: absent, blank, explicit or invalid.
        def unit_of(hash)
          return {"state" => "absent"} unless hash.key?(:unit)

          value = hash[:unit]
          return {"state" => "blank"} if value.nil?

          raw = value.to_s
          return {"state" => "blank"} if raw.strip.empty?

          normalized = UNIT_ALIASES[raw.strip.downcase]
          return {"state" => "explicit", "value" => normalized} if normalized

          {"state" => "invalid", "raw" => raw}
        end

        # Missing units default by form: the old counter form means whole
        # cartons, the new form means kilograms. An explicitly blank unit stays
        # unresolved and requires review.
        def mode_for(form, unit)
          case unit.fetch("state")
          when "absent"
            form == LEGACY_FORM ? "carton" : "kg"
          when "explicit"
            unit.fetch("value")
          else
            nil
          end
        end

        def decimal(value)
          BigDecimal(value.to_s)
        end

        def decimal_string(value)
          return nil if value.nil?

          string = decimal(value).to_s("F")
          string = string.sub(/0+\z/, "").sub(/\.\z/, "") if string.include?(".")
          string == "-0" ? "0" : string
        end

        def date(value)
          return value if value.is_a?(Date) && !value.is_a?(DateTime)

          Date.iso8601(value.to_s)
        end

        def date_string(value)
          date(value).iso8601
        end

        def kg(qty, mode, basis)
          case mode
          when "kg" then decimal_string(qty)
          when "carton"
            return nil unless basis

            decimal_string(decimal(qty) * decimal(basis.fetch("kg_per_carton")))
          end
        end

        def delta(current, previous)
          return nil if current.nil? && previous.nil?

          decimal_string(decimal(current || 0) - decimal(previous || 0))
        end

        def digest(payload)
          Digest::SHA256.hexdigest(::JSON.generate(payload))
        end

        def string(value)
          value.nil? ? nil : value.to_s
        end
      end
    end
  end
end
