# frozen_string_literal: true

module VersionedReports
  class TransferPending < StandardError
    attr_reader :missing_sides

    def initialize(missing_sides)
      @missing_sides = missing_sides
      super("尚缺：#{missing_sides.join('、')}")
    end
  end

  class RevisionNotFound < StandardError; end

  # 版本化发布台账。
  # 所有报文从同一下载地址接收，按 [业务日期, 基线, 版次] 分桶留痕；
  # 同名但范围不同的基线天然隔离，查询与合计绝不跨基线串数。
  class Ledger
    def initialize(clock: -> { Time.now.utc })
      @clock = clock
      @seq = 0
      @receipts = []
      @packets = Hash.new { |hash, key| hash[key] = [] }
      @transfers = {}
      @confirmed_transfer_ids = []
      @transfer_store_state = {}
      @confirmed_correction_ids = []
      @approvals = []
      @frozen_publications = {}
    end

    # 接收一份报文并留痕。重复接收（重发）只新增接收记录，不覆盖旧记录、
    # 也不重算已冻结的历史发布。
    def receive(packet, source_uri:)
      @seq += 1
      receipt = Receipt.new(seq: @seq, packet: packet, source_uri: source_uri)
      @receipts << receipt
      if packet.kind == :transfer
        @transfers[packet.packet_id] = packet
      else
        @packets[packet.revision_key] << packet
      end
      receipt
    end

    def receipts(business_date: nil, baseline: nil)
      @receipts.select do |receipt|
        packet = receipt.packet
        next false if business_date && packet.business_date != business_date
        next false if baseline && !touches_baseline?(packet, baseline)

        true
      end
    end

    # 凭接收记录序号打开当次真实来源（报文内容 + 下载地址），重发前后各自可溯源。
    def open_source(seq)
      receipt = @receipts.find { |item| item.seq == seq }
      raise RevisionNotFound, "接收记录 ##{seq} 不存在" unless receipt

      [receipt.packet, receipt.source_uri]
    end

    def packets_for_baseline(baseline, business_date)
      @packets.keys.select { |date, base, _edition| date == business_date && base == baseline }
               .flat_map { |key| @packets[key] }
    end

    # 单个业务版本的投影：全量未到齐则 ready? 为 false，并给出待补缺口。
    # 投影只反映该基线自己收到的报文；跨区转移在视图组装层统一处理。
    def revision(business_date, baseline, edition)
      key = [business_date, baseline, edition]
      Materializer.project(@packets[key], receipts: receipts_for(key))
    end

    # 已冻结的历史发布：重发整个 v1 也不会改动它，合计保持首次发布时的数值。
    def published_revision(business_date, baseline, edition)
      @frozen_publications.fetch([business_date, baseline, edition]) do
        raise RevisionNotFound, "#{baseline} v#{edition} 尚未发布"
      end
    end

    # 按最新版次重开：只在同一基线内选最新的已就绪版本，
    # 非同基线的门店不会出现；缺件时返回等待视图与缺口，而不是把乙错算成 2 或 0。
    def latest_view(business_date, baseline)
      editions = edition_keys(business_date, baseline)
      ready_projection = editions.map { |edition| revision(business_date, baseline, edition) }
                                  .select(&:ready?)
                                  .last
      return waiting_view(business_date, baseline, editions) unless ready_projection

      freeze_first_publication!(ready_projection)
      snapshot = build_snapshot(ready_projection)
      apply_confirmed_corrections!(snapshot, baseline)
      apply_transfer_effects!(snapshot, baseline)
      snapshot
    end

    # 任一业务版本缺件时，仍可单独查询待补缺口。
    # 已单独批准的更正视为该版次已满足，不再挂缺口。
    def gaps(business_date, baseline)
      edition_keys(business_date, baseline).filter_map do |edition|
        next if confirmed_correction?(business_date, baseline, edition)

        projection = revision(business_date, baseline, edition)
        next if projection.ready?

        Gap.new(business_date: business_date, baseline: baseline,
                edition: edition, missing: projection.missing)
      end
    end

    # 确认跨区转移：读取器保证只能访问两个相关地区的数据；
    # 两边基线任一未就绪则整单挂起，原两份地区报表保持不变，绝不先减后加。
    def confirm_transfer(packet_id, reader)
      packet = @transfers.fetch(packet_id) { raise RevisionNotFound, "转移单 #{packet_id} 不存在" }
      reader.transfer(packet)
      baselines = packet.payload[:baselines]
      missing = baselines.reject { |baseline| latest_ready?(packet.business_date, baseline) }
      raise TransferPending, missing unless missing.empty?

      before = combined_region_totals(packet.business_date, baselines)
      baselines.each { |baseline| reader.packets_for_baseline(baseline, packet.business_date) }

      validate_moves!(packet)
      after = totals_after_transfer(packet)

      approval = record_approval(:transfer, packet, baselines, before, after, reader.scope)
      @confirmed_transfer_ids << packet_id
      packet.payload[:moves].each do |move|
        @transfer_store_state[[packet.business_date, move.store]] =
          { region: move.to_region, packet_id: packet_id }
      end
      approval
    end

    def pending_transfer?(packet_id)
      packet = @transfers[packet_id]
      packet && !@confirmed_transfer_ids.include?(packet_id) &&
        packet.payload[:baselines].any? { |baseline| !latest_ready?(packet.business_date, baseline) }
    end

    # 确认单独更正（同业务日期、明示不同版次）：叠在该基线最新视图之上，
    # 留下批准次序与各地区截点；被更正基线缺件时挂起并报缺口。
    def confirm_correction(packet_id, reader)
      packet = find_packet(packet_id)
      raise RevisionNotFound, "更正 #{packet_id} 不存在" unless packet&.kind == :correction

      reader.packets_for_baseline(packet.baseline, packet.business_date)
      unless latest_ready?(packet.business_date, packet.baseline)
        raise TransferPending, ["#{packet.baseline} 底稿未到齐，更正挂起"]
      end

      before = latest_view(packet.business_date, packet.baseline).region_totals
      @confirmed_correction_ids << packet_id
      after = latest_view(packet.business_date, packet.baseline).region_totals
      record_approval(:correction, packet, [packet.baseline], before, after, reader.scope)
    end

    def approvals(business_date)
      @approvals.select { |approval| approval.business_date == business_date }
    end

    def region_cutoffs(business_date, baseline)
      latest_view(business_date, baseline).region_totals.transform_values do |total|
        { total: total, at: @clock.call.iso8601 }
      end
    end

    def latest_ready?(business_date, baseline)
      edition_keys(business_date, baseline).any? do |edition|
        revision(business_date, baseline, edition).ready?
      end
    end

    private

    def touches_baseline?(packet, baseline)
      return packet.payload[:baselines].include?(baseline) if packet.kind == :transfer

      packet.baseline == baseline
    end

    def edition_keys(business_date, baseline)
      @packets.keys
               .select { |date, base, _edition| date == business_date && base == baseline }
               .map { |_date, _base, edition| edition }
               .sort
    end

    def receipts_for(key)
      @receipts.select { |receipt| receipt.packet.revision_key == key }
    end

    def find_packet(packet_id)
      @packets.values.flatten.find { |packet| packet.packet_id == packet_id }
    end

    def confirmed_correction?(business_date, baseline, edition)
      @packets[[business_date, baseline, edition]].any? do |packet|
        packet.kind == :correction && @confirmed_correction_ids.include?(packet.packet_id)
      end
    end

    # 转移整单校验：所有门店当前归属必须与转出地区一致，否则整单不生效。
    def validate_moves!(packet)
      current = combined_store_state(packet.business_date, packet.payload[:baselines])
      packet.payload[:moves].each do |move|
        existing = current[move.store]
        next if existing && existing[:region] == move.from_region

        raise InvalidTransfer,
              "门店 #{move.store} 当前归属 #{existing&.fetch(:region).inspect}，无法从 #{move.from_region} 转出"
      end
    end

    def totals_after_transfer(packet)
      current = combined_store_state(packet.business_date, packet.payload[:baselines])
      packet.payload[:moves].each { |move| current[move.store][:region] = move.to_region }
      current.each_value.with_object(Hash.new(0)) do |entry, totals|
        totals[entry[:region]] += entry[:value]
      end
    end

    def combined_store_state(business_date, baselines)
      baselines.each_with_object({}) do |baseline, state|
        snapshot = latest_view(business_date, baseline)
        snapshot.store_values.each do |store, value|
          state[store] = { value: value, region: snapshot.store_regions[store] }
        end
      end
    end

    # 在视图组装层套用已确认转移：迁出门店移出原基线视图，迁入门店并入新基线视图。
    # 不修改任何底稿投影，因此不存在先减后加的中间态。
    def apply_transfer_effects!(snapshot, baseline)
      allowed = baseline_regions(snapshot.business_date, baseline)
      @transfer_store_state.each do |(business_date, store), state|
        next unless business_date == snapshot.business_date

        if state[:region] && allowed.include?(state[:region])
          snapshot.store_values[store] ||= transferred_value(business_date, store)
          snapshot.store_regions[store] = state[:region]
        elsif snapshot.store_regions[store] && !allowed.include?(state[:region])
          snapshot.store_values.delete(store)
          snapshot.store_regions.delete(store)
        end
      end
      recalculate_totals!(snapshot)
    end

    def transferred_value(business_date, store)
      @packets.values.flatten
              .select { |packet| packet.business_date == business_date && packet.payload[:lines] }
              .flat_map { |packet| packet.payload[:lines] }
              .find { |line| line.store == store }&.value || 0
    end

    def apply_confirmed_corrections!(snapshot, baseline)
      @packets.values.flatten
               .select { |packet| packet.kind == :correction }
               .select { |packet| @confirmed_correction_ids.include?(packet.packet_id) }
               .select { |packet| packet.baseline == baseline && packet.business_date == snapshot.business_date }
               .sort_by(&:received_at)
               .each do |packet|
                 Materializer.apply_lines!(snapshot.store_values, snapshot.store_regions,
                                           packet.payload[:lines])
                 recalculate_totals!(snapshot)
               end
    end

    def recalculate_totals!(snapshot)
      snapshot.region_totals = totals_by_region(snapshot.store_values, snapshot.store_regions)
      snapshot.grand_total = snapshot.region_totals.values.sum
      snapshot.cutoffs = snapshot.region_totals.transform_values { |_total| @clock.call.iso8601 }
    end

    def baseline_regions(business_date, baseline)
      @packets.values
               .flatten
               .select { |packet| packet.business_date == business_date && packet.baseline == baseline }
               .flat_map { |packet| (packet.payload[:lines] || []).map(&:region) }
               .compact
               .uniq
    end

    def combined_region_totals(business_date, baselines)
      baselines.each_with_object({}) do |baseline, totals|
        totals.merge!(latest_view(business_date, baseline).region_totals) { |_region, left, right| left + right }
      end
    end

    def totals_by_region(values, regions)
      values.each_with_object(Hash.new(0)) do |(store, value), totals|
        totals[regions[store]] += value
      end
    end

    def record_approval(kind, packet, baselines, before, after, scope)
      approval = Approval.new(
        seq: @approvals.size + 1,
        kind: kind,
        packet_id: packet.packet_id,
        business_date: packet.business_date,
        baselines: baselines,
        region_totals_before: before,
        region_totals_after: after,
        cutoffs: after.transform_values { |total| { total: total, at: @clock.call.iso8601 } },
        access_scope: scope,
        approved_at: @clock.call
      )
      @approvals << approval
      approval
    end

    def freeze_first_publication!(projection)
      key = [projection.business_date, projection.baseline, projection.edition]
      @frozen_publications[key] ||= build_snapshot(projection)
    end

    def build_snapshot(projection)
      Snapshot.new(
        business_date: projection.business_date,
        baseline: projection.baseline,
        edition: projection.edition,
        status: :published,
        store_values: projection.store_values.dup,
        store_regions: projection.store_regions.dup,
        region_totals: projection.region_totals,
        grand_total: projection.grand_total,
        receipts: projection.receipts,
        cutoffs: projection.region_totals.transform_values { |_total| @clock.call.iso8601 },
        gap: nil
      )
    end

    def waiting_view(business_date, baseline, editions)
      missing = editions.flat_map do |edition|
        revision(business_date, baseline, edition).missing
      end.uniq
      Snapshot.new(
        business_date: business_date,
        baseline: baseline,
        edition: editions.last,
        status: :waiting,
        store_values: {},
        store_regions: {},
        region_totals: {},
        grand_total: nil,
        receipts: receipts(business_date: business_date, baseline: baseline),
        cutoffs: {},
        gap: Gap.new(business_date: business_date, baseline: baseline,
                     edition: editions.last, missing: missing)
      )
    end
  end
end
