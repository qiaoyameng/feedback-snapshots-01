# frozen_string_literal: true

module Commission
  # 一次跨组更正（跨组补件）。
  #
  # 关键：目标用稳定坐标 target_uid（形如 "GB/B-07"）定位，origin_uid 记录
  # 补件来源格位（如 "GA/A-04"，界面显示号可能是 "3"）。绝不使用显示号或下标。
  class Correction
    attr_reader :id, :target_uid, :origin_uid, :attributes, :description

    def initialize(id:, target_uid:, attributes:, origin_uid: nil, description: "")
      raise ArgumentError, "correction id 必填" if id.to_s.empty?
      raise ArgumentError, "target_uid 必填" if target_uid.to_s.empty?

      @id = id
      @target_uid = target_uid
      @origin_uid = origin_uid
      @attributes = attributes.transform_keys(&:to_sym)
      @description = description
    end

    def self.from_manifest(h)
      new(
        id: h["id"],
        target_uid: h["target_uid"],
        origin_uid: h["origin_uid"],
        description: h["description"].to_s,
        attributes: h["attributes"].transform_keys(&:to_sym).transform_values do |value|
          value.is_a?(Hash) ? value : value
        end
      )
    end
  end

  class CorrectionChange
    attr_reader :correction_id, :uid, :changed, :before_presence, :after_presence, :applied_fields

    def initialize(correction_id:, uid:, changed:, before_presence:, after_presence:, applied_fields:)
      @correction_id = correction_id
      @uid = uid
      @changed = changed
      @before_presence = before_presence
      @after_presence = after_presence
      @applied_fields = applied_fields
    end

    def changed?
      @changed
    end
  end

  # 把更正应用到 Grid；同一更正连续应用两次必须幂等（第二次 changed=false），
  # 这是防止“连续改两次多出一个已登记空格”的第一道闸。
  class CorrectionApplier
    WRITABLE_FIELDS = %i[verdict torque supplement_of correction_id].freeze

    def self.apply(grid, correction)
      slot = grid.find_slot(correction.target_uid) # 坐标不存在直接报错
      before_h = slot.canonical_h
      before_presence = slot.presence

      correction.attributes.each do |field, value|
        unless WRITABLE_FIELDS.include?(field)
          raise ArgumentError, "更正不允许写字段 #{field.inspect}"
        end

        case field
        when :verdict
          slot.verdict = value.to_s
          slot.verdict_present = true # 更正写入的结论是“已登记值”
        when :torque
          slot.torque = value
        when :supplement_of
          slot.supplement_of = value
        when :correction_id
          slot.correction_id = value
        end
      end

      after_h = slot.canonical_h
      changed = before_h != after_h
      CorrectionChange.new(
        correction_id: correction.id,
        uid: slot.uid,
        changed: changed,
        before_presence: before_presence.to_s,
        after_presence: slot.presence.to_s,
        applied_fields: correction.attributes.keys
      )
    end
  end
end
