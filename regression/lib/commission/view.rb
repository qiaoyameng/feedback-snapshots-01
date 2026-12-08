# frozen_string_literal: true

module Commission
  # 前置筛选：在进入 Dry::Schema 之前剔除若干项（如 withdrawn/exempt）。
  # 被筛掉的槽仍是原签发格位台账的一部分（回写时保留身份），只是不进入本批校验。
  class PreFilter
    DEFAULT_REJECT_STATUSES = %w[withdrawn exempt].freeze

    def initialize(reject_statuses: DEFAULT_REJECT_STATUSES)
      @reject_statuses = reject_statuses
    end

    # 返回 true 表示该项应被前置筛掉。
    def rejected?(slot)
      @reject_statuses.include?(slot.status.to_s)
    end

    def rejected_uids(grid)
      grid.slots.select { |slot| rejected?(slot) }.map(&:uid)
    end

    def apply(group)
      group.slots.reject { |slot| rejected?(slot) }
    end
  end

  # 一轮“只改变显示顺序”的修订。它不增删、不改值，只给出组/槽的显示排列。
  class OrderRevision
    STRATEGIES = %i[issued reverse_slots lex_display reverse_groups_lex].freeze

    attr_reader :id, :strategy, :description

    def initialize(id:, strategy:, description: "")
      unless STRATEGIES.include?(strategy)
        raise ArgumentError, "未知重排策略 #{strategy.inspect}"
      end

      @id = id
      @strategy = strategy
      @description = description
    end

    def order_groups(groups)
      ordered = groups.sort_by(&:order)
      case strategy
      when :issued, :reverse_slots, :lex_display then ordered
      when :reverse_groups_lex then ordered.reverse
      else raise ArgumentError, strategy.inspect
      end
    end

    def order_slots(slots)
      case strategy
      when :issued then slots
      when :reverse_slots then slots.reverse
      when :lex_display, :reverse_groups_lex
        slots.sort_by { |slot| [slot.display_no, slot.uid] }
      else raise ArgumentError, strategy.inspect
      end
    end

    # 两轮不同重排 + 初始签发顺序。
    def self.initial
      new(id: "rev-0-issued", strategy: :issued, description: "原签发格位顺序")
    end

    def self.round_one_reverse
      new(id: "rev-1-reverse-slots", strategy: :reverse_slots,
          description: "第一轮重排：组序不变，组内槽位整体逆序")
    end

    def self.round_two_lex
      new(id: "rev-2-lex-display", strategy: :reverse_groups_lex,
          description: "第二轮重排：组序逆序，组内按显示号字符串字典序（03 在 3 之前）")
    end
  end

  # 某一检查点实际送入 Dry 的视图：筛选 + 重排后的两层数组，以及配套 Provenance。
  class DisplayView
    def initialize(grid, revision:, filter: PreFilter.new)
      @grid = grid
      @revision = revision
      @filter = filter
      @view_groups = build_view_groups
      @provenance = Provenance.new(@view_groups)
    end

    attr_reader :grid, :revision, :filter, :view_groups, :provenance

    def validated_slot_count
      @view_groups.sum { |group| group[:slots].size }
    end

    # 该视图下按显示顺序排列的 uid（清单/预期核对用）。
    def view_uid_order
      @view_groups.flat_map { |group| group[:slots].map(&:uid) }
    end

    def group_uid_order
      @view_groups.map { |group| group[:gid] }
    end

    # 构造喂给 Dry::Schema 的哈希。两种格式使用各自的键名，但空/缺编码一致。
    def payload(format)
      case format
      when FORMAT_JSON then json_payload(format)
      when FORMAT_COUNTER then counter_payload(format)
      else raise ArgumentError, format.inspect
      end
    end

    def validate(format)
      schema = Schemas.for(format)
      result = schema.call(payload(format))
      receipts = ReceiptMapper.call(
        result,
        provenance,
        format: format,
        checkpoint: revision.id
      )
      ValidationOutcome.new(result: result, receipts: receipts, view: self, format: format)
    end

    private

    def build_view_groups
      ordered_groups = revision.order_groups(@grid.groups)
      ordered_groups.map do |group|
        kept = filter.apply(group)
        ordered_slots = revision.order_slots(kept)
        { gid: group.gid, title: group.title, order: group.order, slots: ordered_slots }
      end
    end

    def base_meta(format)
      { format: format == FORMAT_JSON ? JSON_FORMAT : CF_FORMAT }
    end

    def json_payload(format)
      meta = base_meta(format)
      meta.merge!(
        sheet_id: @grid.form_id,
        title: @grid.title,
        issued_at: @grid.issued_at,
        groups: @view_groups.map do |group|
          {
            group_id: group[:gid],
            group_title: group[:title],
            order: group[:order],
            processes: group[:slots].map { |slot| json_slot(slot) }
          }
        end
      )
    end

    def counter_payload(format)
      meta = base_meta(format)
      meta.merge!(
        form_id: @grid.form_id,
        title: @grid.title,
        issued_at: @grid.issued_at,
        groups: @view_groups.map do |group|
          {
            group_code: group[:gid],
            group_title: group[:title],
            order: group[:order],
            slots: group[:slots].map { |slot| counter_slot(slot) }
          }
        end
      )
    end

    def json_slot(slot)
      h = {
        cell: slot.cell,
        display_no: slot.display_no,
        code: slot.code,
        name: slot.name
      }
      h[:torque] = slot.torque unless slot.torque.nil?
      h[:status] = slot.status if slot.status
      h[:supplement_of] = slot.supplement_of if slot.supplement_of
      h[:correction_id] = slot.correction_id if slot.correction_id
      h[:verdict] = slot.verdict.to_s if slot.verdict_present
      h
    end

    def counter_slot(slot)
      h = {
        cell_ref: slot.cell,
        display_no: slot.display_no,
        code: slot.code,
        name: slot.name
      }
      h[:torque] = slot.torque unless slot.torque.nil?
      h[:status] = slot.status if slot.status
      h[:supplement_of] = slot.supplement_of if slot.supplement_of
      h[:correction_id] = slot.correction_id if slot.correction_id
      h[:verdict] = slot.verdict.to_s if slot.verdict_present
      h
    end
  end

  # 一次 Dry 校验的完整产物。
  class ValidationOutcome
    def initialize(result:, receipts:, view:, format:)
      @result = result
      @receipts = receipts
      @view = view
      @format = format
    end

    attr_reader :result, :receipts, :view, :format

    def success?
      @result.success?
    end

    def receipt_signatures
      @receipts.map(&:signature_h)
    end

    def receipt_uids
      @receipts.map(&:uid)
    end
  end
end
