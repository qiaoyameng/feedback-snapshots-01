# frozen_string_literal: true

module Backfill
  # Recovery diagnostic. Derives the 正在生效 / 待核 / 需重新处理 scopes from
  # the durable store and the actual signed materials — never from the job
  # log and never from value equality.
  #
  #   正在生效 (effective)  - live record, receipt on file, payload hash
  #                           matches the signed original. These rows are
  #                           never re-validated.
  #   待核 (pending)        - live record whose confirmation reply was lost
  #                           (receipt missing although the durable record
  #                           exists). Verify and re-issue the confirmation;
  #                           do NOT reprocess.
  #   需重新处理 (reprocess) - hook finished but storage never received the
  #                           record (receipt not yet generated), the old
  #                           transaction was rolled back, or the stored row
  #                           is not the newly signed original.
  class Diagnostic
    SCOPE_LABELS = {effective: "正在生效", pending: "待核", reprocess: "需重新处理"}.freeze

    REASONS = {
      confirmed: "实收且回执在案",
      retraction_confirmed: "词义撤回已实收并确认",
      confirmation_lost: "存储实收但确认回包丢失（回执缺失但记录在案）",
      never_stored: "钩子跑完但存储未收到，回执尚未生成",
      rolled_back: "旧事务实收后已被回滚",
      origin_mismatch: "库存记录非新签原件（同号补发）"
    }.freeze

    attr_reader :scopes, :details, :revalidations, :revalidated_confirmed_unchanged

    def initialize(store:, signed_materials:, processor: nil)
      @store = store
      @materials = signed_materials
      @processor = processor
      @scopes = {effective: [], pending: [], reprocess: []}
      @details = {}
      @revalidations = 0
      @revalidated_confirmed_unchanged = 0
    end

    def run
      @materials.each { |reg, material| classify(reg, material) }
      self
    end

    def classification
      @scopes.each_with_object({}) do |(scope, regs), out|
        regs.each { |reg| out[reg] = scope }
      end
    end

    private

    def classify(reg, material)
      live = @store.live_entry(reg)

      if live.nil?
        classify_absent(reg, material)
      elsif live[:ph] != material[:content_hash]
        classify_mismatch(reg, material, live)
      elsif !live[:rcp]
        record = @store.fetch_record(reg) # durable proof: received, only the confirmation is lost
        add(:pending, reg, :confirmation_lost, verified: !record.nil?)
      else
        # 已确认、仍有效、未换原件：绝不重新校验（revalidated_confirmed_unchanged 保持为零）
        add(:effective, reg, material[:retracted] ? :retraction_confirmed : :confirmed)
      end
    end

    def classify_absent(reg, material)
      rolled = @store.rolled_back_entry(reg)
      if rolled
        record = @store.fetch_rolled_back(reg)
        same_value = record && record.dig(:pl, :vocab) == material[:vocab]
        add(:reprocess, reg, :rolled_back,
            receipt_was_issued: rolled[:rcp], same_value_trap: same_value)
      else
        add(:reprocess, reg, :never_stored, receipt_was_issued: false)
      end
    end

    def classify_mismatch(reg, _material, _live)
      record = @store.fetch_record(reg)
      if @processor && record
        # Only stale/orphan payloads are re-validated. A confirmed row whose
        # original never changed never reaches this branch (it has a matching
        # payload hash), so revalidating here can never touch the protected
        # class tracked by revalidated_confirmed_unchanged.
        @processor.call(record[:pl])
        @revalidations += 1
      end
      add(:reprocess, reg, :origin_mismatch, stored_doc: record && record.dig(:pl, :origin, :doc_id))
    end

    def add(scope, reg, reason, extra = {})
      @scopes[scope] << reg
      @details[reg] = {scope: scope, reason: reason}.merge(extra)
    end
  end
end
