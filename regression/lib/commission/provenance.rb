# frozen_string_literal: true

module Commission
  # 校验载荷的“视图下标 -> 原签发坐标”台账。
  #
  # Dry::Schema 错误路径里的数字是【当前校验载荷】的数组下标；载荷经过
  # 前置筛选与显示重排后，下标与原签发格位顺序不再一致。Provenance 是唯一
  # 允许把路径还原成 (gid, uid) 的地方，且只认稳定坐标，不认显示号。
  class Provenance
    PathResolution = Struct.new(
      :gid, :uid, :slot, :group_view_index, :slot_view_index, :field, :inner_segment,
      keyword_init: true
    )

    def initialize(view_groups)
      @view_groups = view_groups # [{ gid:, slots: [Slot,...] }]，已按当前显示顺序
      @outer_gids = @view_groups.map { |group| group[:gid] }
      @slot_uids = @view_groups.to_h { |group| [group[:gid], group[:slots].map(&:uid)] }
      @slot_objects = @view_groups.to_h do |group|
        [group[:gid], group[:slots].each_with_object({}) { |slot, acc| acc[slot.uid] = slot }]
      end
    end

    attr_reader :view_groups

    # path 例：[:groups, 2, :processes, 3, :verdict]
    def resolve(path)
      path = path.map(&:to_sym) unless path.first.is_a?(Symbol)
      unless path.size >= 5 && path[0] == :groups && path[1].is_a?(Integer) &&
             path[3].is_a?(Integer)
        raise ProvenanceError, "无法把非两层数组路径还原到签发格位: #{path.inspect}"
      end

      outer_index = path[1]
      inner_segment = path[2]
      slot_index = path[3]
      field = path[4]

      gid = @outer_gids[outer_index]
      raise ProvenanceError, "错误路径外层下标 #{outer_index} 超出视图组数" if gid.nil?

      uid = @slot_uids.fetch(gid).fetch(slot_index) do
        raise ProvenanceError, "错误路径内层下标 #{slot_index} 超出组 #{gid} 的视图槽数"
      end
      slot = @slot_objects.fetch(gid).fetch(uid)

      PathResolution.new(
        gid: gid,
        uid: uid,
        slot: slot,
        group_view_index: outer_index,
        slot_view_index: slot_index,
        field: field,
        inner_segment: inner_segment
      )
    end

    # 由稳定坐标反推某检查点下的原始 Dry 路径（供预期逐项比对）。
    def path_for(uid, field, format)
      gid, cell = uid.split("/", 2)
      group_index = @outer_gids.index(gid)
      slot_index = @slot_uids.fetch(gid).index(uid)
      raise ProvenanceError, "坐标 #{uid} 不在当前视图中（可能已被前置筛掉）" if group_index.nil? || slot_index.nil?

      [:groups, group_index, Schemas.inner_segment(format), slot_index, field.to_sym]
    end

    def view_index_of(uid)
      gid, = uid.split("/", 2)
      [@outer_gids.index(gid), @slot_uids.fetch(gid).index(uid)]
    end
  end

  class ProvenanceError < CommissionError; end
end
