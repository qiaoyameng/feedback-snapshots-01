# frozen_string_literal: true

class CSV
  module Archive
    # Builds a plain, comparable reconciliation report from a record.
    module Reconciliation
      module_function

      def for(record)
        {
          identity: record.identity,
          receipt: record.receipt,
          line_number: record.line_number,
          end_line_number: record.end_line_number,
          offset: record.offset,
          end_offset: record.end_offset,
          byte_range: record.offset...record.end_offset,
          fields: record.fields.collect do |field|
            {
              index: field.index,
              name: field.name,
              type: field.type,
              value: field.value,
              quoted: field.quoted?,
              offset: field.offset,
              bytesize: field.bytesize,
              byte_range: field.offset...(field.offset + field.bytesize),
            }
          end,
          types: record.types,
          quoted: record.quoted,
        }
      end
    end
  end
end
