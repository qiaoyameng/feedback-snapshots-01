# frozen_string_literal: true

module Commission
  # 单个原签发格位（工序槽）。
  #
  # +uid+ 是跨格式、跨重排、跨组更正都不变的稳定坐标 "<gid>/<cell>"。
  # +display_no+ 只是界面/表单上印刷的显示号字符串，"03" 与 "3" 不同，
  # 且同一显示号可在不同组重复。
  class Slot
    attr_reader :gid, :cell, :display_no, :code, :name
    attr_accessor :verdict, :verdict_present, :torque, :status, :supplement_of, :correction_id

    def initialize(gid:, cell:, display_no:, code:, name:,
                   verdict: nil, verdict_present: false, torque: nil,
                   status: nil, supplement_of: nil, correction_id: nil)
      @gid = gid
      @cell = cell
      @display_no = display_no.to_s
      @code = code
      @name = name
      @verdict = verdict
      @verdict_present = verdict_present
      @torque = torque
      @status = status
      @supplement_of = supplement_of
      @correction_id = correction_id
    end

    def uid
      "#{gid}/#{cell}"
    end

    # :filled | :registered_blank | :missing
    def presence
      if verdict_present && !verdict.to_s.empty?
        :filled
      elsif verdict_present
        :registered_blank
      else
        :missing
      end
    end

    def registered_blank?
      presence == :registered_blank
    end

    def missing?
      presence == :missing
    end

    def filtered_out?(filter)
      filter.call(self)
    end

    # 用于逐项比对的规范化描述（不含易变的对象身份）。
    def canonical_h
      {
        uid: uid,
        gid: gid,
        cell: cell,
        display_no: display_no,
        code: code,
        name: name,
        presence: presence.to_s,
        verdict: verdict_present ? verdict.to_s : nil,
        torque: torque.nil? ? nil : torque,
        torque_kind: torque.nil? ? nil : (torque.is_a?(Numeric) ? "number" : "raw_string"),
        status: status,
        supplement_of: supplement_of,
        correction_id: correction_id
      }
    end

    def ==(other)
      other.is_a?(Slot) && canonical_h == other.canonical_h
    end

    alias eql? ==
  end

  class Group
    attr_reader :gid, :title, :order, :slots

    def initialize(gid:, title:, order:, slots: [])
      @gid = gid
      @title = title
      @order = order.to_i
      @slots = slots
    end

    def uid
      gid
    end

    def add(slot)
      @slots << slot
      slot
    end

    def canonical_h
      {
        gid: gid,
        title: title,
        order: order,
        slots: slots.map(&:canonical_h)
      }
    end

    def ==(other)
      other.is_a?(Group) && canonical_h == other.canonical_h
    end
  end

  # 一份原签发格位表的领域模型（旧柜台表单与 JSON 工序表共用）。
  class Grid
    attr_reader :kind, :form_id, :title, :issued_at, :groups

    def initialize(kind:, form_id:, title:, issued_at:, groups:)
      @kind = kind # :counter_form | :process_json
      @form_id = form_id
      @title = title
      @issued_at = issued_at
      @groups = groups
      assert_unique_uids!
    end

    def slots
      groups.flat_map(&:slots)
    end

    def slot_count
      slots.size
    end

    def find_slot(uid)
      slots.find { |slot| slot.uid == uid } ||
        raise(UnknownSlotError, "原签发格位不存在: #{uid.inspect}（不能凭显示号或下标认槽）")
    end

    def slot?(uid)
      slots.any? { |slot| slot.uid == uid }
    end

    def group(gid)
      groups.find { |group| group.gid == gid } ||
        raise(UnknownGroupError, "原签发组不存在: #{gid.inspect}")
    end

    def registered_blank_uids
      slots.select(&:registered_blank?).map(&:uid)
    end

    def missing_uids
      slots.select(&:missing?).map(&:uid)
    end

    def canonical_h
      {
        kind: kind.to_s,
        form_id: form_id,
        title: title,
        issued_at: issued_at,
        group_count: groups.size,
        slot_count: slot_count,
        registered_blank_uids: registered_blank_uids,
        missing_uids: missing_uids,
        groups: groups.map(&:canonical_h)
      }
    end

    # 与另一份解析结果逐项比较【原签发格位】本身（组/槽坐标与状态）。
    # 两种原格式的文档号/标题不同（CF-62921 vs JS-62921），不参与格位一致性比较。
    def same_issued_grid?(other)
      issued_tree_h == other.issued_tree_h
    end

    def issued_tree_h
      {
        issued_at: issued_at,
        group_count: groups.size,
        slot_count: slot_count,
        registered_blank_uids: registered_blank_uids,
        missing_uids: missing_uids,
        groups: groups.map(&:canonical_h)
      }
    end

    def canonical_grid_h
      {
        form_id: form_id,
        title: title,
        issued_at: issued_at,
        groups: groups.map(&:canonical_h)
      }
    end

    private

    def assert_unique_uids!
      duplicates = slots.group_by(&:uid).select { |_uid, list| list.size > 1 }
      return if duplicates.empty?

      raise DuplicateCoordinateError,
            "稳定签发坐标重复: #{duplicates.keys.inspect}"
    end
  end

  class CommissionError < StandardError; end
  class UnknownSlotError < CommissionError; end
  class UnknownGroupError < CommissionError; end
  class DuplicateCoordinateError < CommissionError; end
  class FormatParseError < CommissionError; end
end
