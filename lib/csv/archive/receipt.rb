# frozen_string_literal: true

require "digest"

class CSV
  module Archive
    # A stable digest of the logical content of a record.
    #
    # The receipt ignores physical column order and wire quoting, so the same
    # record always produces the same receipt. It is used to suppress an
    # already confirmed record after a reorder or a recovery.
    module Receipt
      module_function

      def compute(record)
        entries = record.fields.collect do |field|
          name = field.name.nil? ? "##{field.index}" : field.name.to_s
          value = field.value
          canonical =
            if value.nil?
              "nil"
            else
              "#{field.type}:#{value.to_s.inspect}"
            end
          [name, canonical]
        end
        canonical = entries.sort_by(&:first).collect do |name, value|
          "#{name}=#{value}"
        end.join("\u0000")
        "sha256:#{Digest::SHA256.hexdigest(canonical)}"
      end
    end
  end
end
