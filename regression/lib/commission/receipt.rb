# frozen_string_literal: true

module Commission
  # 一份错误回执：既保留 Dry 的原始视图路径，又携带还原后的原签发格位坐标。
  class Receipt
    FIELDS = %i[
      format checkpoint raw_path field kind predicate message
      uid gid display_no code group_view_index slot_view_index
    ].freeze

    def initialize(attributes)
      FIELDS.each do |name|
        instance_variable_set(:"@#{name}", attributes[name])
      end
    end

    FIELDS.each { |name| attr_reader name }

    # 与 expected_62921.json 逐项比对的签名（顺序即 Dry 遍历顺序）。
    def signature_h
      {
        "uid" => uid,
        "gid" => gid,
        "field" => field.to_s,
        "kind" => kind,
        "predicate" => predicate,
        "raw_path" => raw_path.map(&:to_s),
        "group_view_index" => group_view_index,
        "slot_view_index" => slot_view_index,
        "display_no" => display_no,
        "code" => code
      }
    end

    def to_h
      signature_h.merge("checkpoint" => checkpoint, "message" => message)
    end

    def self.from_dry_error(error, provenance:, format:, checkpoint:)
      resolution = provenance.resolve(error.path)
      new(
        format: format,
        checkpoint: checkpoint,
        raw_path: error.path,
        field: resolution.field,
        kind: Schemas.classify(error),
        predicate: error.predicate.to_s,
        message: error.text,
        uid: resolution.uid,
        gid: resolution.gid,
        display_no: resolution.slot.display_no,
        code: resolution.slot.code,
        group_view_index: resolution.group_view_index,
        slot_view_index: resolution.slot_view_index
      )
    end
  end

  class ReceiptMapper
    def self.call(schema_result, provenance, format:, checkpoint:)
      schema_result.errors.map do |error|
        Receipt.from_dry_error(
          error,
          provenance: provenance,
          format: format,
          checkpoint: checkpoint
        )
      end
    end
  end
end
