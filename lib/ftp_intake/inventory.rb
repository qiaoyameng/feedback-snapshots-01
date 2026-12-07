# frozen_string_literal: true

require "digest"

module FtpIntake
  # 同一个库存查询返回的单行视图。迁移核对、回切核对、每次恢复的依据，
  # 都通过 Inventory#query 读取，不允许各作业另起一套口径。
  class InventoryView
    attr_accessor :site, :dir, :name, :status, :recv_no, :content, :tail_mark,
                  :basis, :basis_kind, :basis_gen, :basis_recv, :updated_step, :trail

    def initialize(site:, dir:, name:)
      @site = site
      @dir = dir
      @name = name
      @status = :unknown
      @recv_no = nil
      @content = nil
      @tail_mark = nil
      @basis = nil
      @basis_kind = nil
      @basis_gen = nil
      @basis_recv = nil
      @updated_step = nil
      @trail = []
    end

    def present?
      status == :present
    end

    def absent?
      status == :absent
    end

    def to_h
      {
        site: site, dir: dir, name: name, status: status, recv_no: recv_no,
        content: content, tail_mark: tail_mark, basis: basis, basis_kind: basis_kind,
        basis_gen: basis_gen, basis_recv: basis_recv, updated_step: updated_step
      }
    end
  end

  # 库存：老账（六字段账本）+ 证据流水（对账结论与依据）的统一查询入口。
  #
  # 两条不可破坏的规矩：
  # 1. MLSD 只有在一个目录的清单完整走完时，才能把“此前已知、但清单里没有”
  #    的文件判为消失；清单中断（如传输失败、426）一律保留旧账。
  # 2. 证据按代次/接收号定新旧：旧代次的重放清单不能覆盖更新的来件事实；
  #    晚到的低接收号旧件不能回滚最近接收号高水位与现行内容。
  class Inventory
    PRESENT = :present
    ABSENT = :absent
    UNKNOWN = :unknown

    def initialize(ledger:, journal: EvidenceJournal.new, ledger_source: "legacy_ledger.tsv",
                   ledger_path: nil)
      @ledger = ledger
      @journal = journal
      @ledger_source = ledger_source
      @ledger_path = ledger_path
      @views = {}
      ledger.each { |entry| seed_view(entry) }
    end

    attr_reader :ledger, :journal, :ledger_path, :ledger_source

    # 从种子老账 + 证据流水重建库存，供独立进程用同一个 query 复核落盘状态。
    def self.rebuild(seed_ledger_path:, journal_path:)
      ledger = LegacyLedger.load(seed_ledger_path)
      journal = EvidenceJournal.new(journal_path)
      inventory = new(
        ledger: ledger,
        journal: journal,
        ledger_source: File.basename(seed_ledger_path),
        ledger_path: nil
      )
      journal.events.each { |event| inventory.reduce_event(event) }
      inventory
    end

    def save_ledger(path = @ledger_path)
      return nil unless path
      @ledger.save(path)
    end

    # 统一库存查询：返回带当前状态与依据的视图，并挂上该键的完整证据链。
    def query(site, dir, name)
      view = ensure_view(site, dir, name)
      view.trail = @journal.for_key(site, dir, name)
      view
    end

    def all_queries
      keys = @ledger.entries.map(&:key)
      keys.to_h { |site, dir, name| [[site, dir, name], query(site, dir, name)] }
    end

    # 目录级清单状态：完整代次水位与失败记录（“走完一个目录的清单”的凭据）。
    def directory_scans(site, dir)
      events = @journal.for_directory(site, dir)
      scans = events.select { |event| %w[scan_completed scan_failed].include?(event["kind"]) }
      completed = scans.select { |event| event["kind"] == "scan_completed" }
      failed = scans.select { |event| event["kind"] == "scan_failed" }
      {
        completed: completed,
        failed: failed,
        watermark: completed.map { |event| event["generation"].to_i }.max
      }
    end

    def note(kind, **fields)
      @journal.append(kind, **fields)
    end

    # 旧 NLST 入口读到一件来件后的入账判定。
    # 返回 { applied: true/false, reason: ... }；只有成功读取并解析才会走到这里。
    def apply_piece(site, dir, name, recv_no:, content:, tail_mark:, step:, group: nil)
      key = [site, dir, name]
      view = ensure_view(site, dir, name)
      digest = Digest::SHA256.hexdigest(content.to_s)

      @journal.append(
        "piece_received", key: key, site: site, dir: dir, name: name,
        recv_no: recv_no, tail_mark: tail_mark, content_digest: digest,
        step: step, group: group || step
      )

      if view.recv_no && recv_no <= view.recv_no
        @journal.append(
          "piece_stale", key: key, site: site, dir: dir, name: name,
          incoming_recv: recv_no, high_water: view.recv_no, step: step,
          reason: "来件接收号不高于最近接收号断点，旧件不得回滚现行内容与尾页记号"
        )
        return { applied: false, reason: "stale_recv",
                 incoming_recv: recv_no, high_water: view.recv_no }
      end

      basis = "nlst-read:#{step}#recv#{recv_no}"
      view.status = PRESENT
      view.recv_no = recv_no
      view.content = content
      view.tail_mark = tail_mark
      view.basis_kind = :piece
      view.basis_recv = recv_no
      view.basis_gen = nil
      view.basis = basis
      view.updated_step = step

      @ledger.upsert(LedgerEntry.new(
        site: site, dir: dir, name: name, recv_no: recv_no,
        content: content, tail_mark: tail_mark
      ))

      @journal.append(
        "piece_applied", key: key, site: site, dir: dir, name: name,
        recv_no: recv_no, tail_mark: tail_mark, content: content,
        content_digest: digest, step: step, group: group || step, basis: basis
      )
      { applied: true, reason: "applied", basis: basis, recv_no: recv_no }
    end

    def record_read_failure(site, dir, name, step, error:)
      @journal.append(
        "piece_read_failed", key: [site, dir, name], site: site, dir: dir, name: name,
        step: step, error: error,
        reason: "未真正读到文件，按旧规矩不改账"
      )
      { applied: false, reason: "read_failed", error: error }
    end

    # MLSD 目录对账结果落账。scan 为 FtpIntake::MlsdScan。
    def apply_mlsd_scan(scan)
      site = scan.site
      dir = scan.dir
      known_names = @ledger.names_in_directory(site, dir)
      known_keys = known_names.map { |name| [site, dir, name] }

      unless scan.complete
        @journal.append(
          "scan_failed", site: site, dir: dir, generation: scan.generation,
          run_id: scan.run_id, artifact: scan.artifact, replay: scan.replay,
          step: scan.step, error: scan.error,
          reason: "目录清单未走完，不能据此确认任何已知文件消失，旧账全部保留"
        )
        return {
          complete: false, reconciled: false,
          retained: known_names, retained_keys: known_keys,
          absent: [], suppressed: [], seen: [], unbooked: [],
          scan: scan
        }
      end

      listed_names = scan.file_names
      digest = scan.listing_digest
      @journal.append(
        "scan_completed", site: site, dir: dir, generation: scan.generation,
        run_id: scan.run_id, artifact: scan.artifact, replay: scan.replay,
        step: scan.step, names: listed_names, listing_digest: digest,
        entry_count: scan.entries.size
      )

      seen = []
      absent = []
      suppressed = []
      unbooked = listed_names - known_names

      known_names.each do |name|
        view = ensure_view(site, dir, name)

        if listed_names.include?(name)
          seen << name
          @journal.append(
            "mlsd_seen", key: [site, dir, name], site: site, dir: dir, name: name,
            generation: scan.generation, artifact: scan.artifact, replay: scan.replay,
            step: scan.step, listing_digest: digest
          )
          if view.absent? && (view.basis_gen.nil? || scan.generation >= view.basis_gen)
            view.status = PRESENT
            view.basis_kind = :mlsd_seen
            view.basis_gen = scan.generation
            view.basis = "mlsd-seen:#{scan.artifact}"
            view.updated_step = scan.step
          end
          next
        end

        # 清单完整且没有该已知文件 -> 缺席候选。
        if view.recv_no && scan.generation <= view.recv_no
          # 旧代次清单（典型为重放的历史清单）不得覆盖更新的来件事实。
          suppressed << name
          @journal.append(
            "absence_suppressed", key: [site, dir, name], site: site, dir: dir, name: name,
            scan_generation: scan.generation, last_recv: view.recv_no,
            artifact: scan.artifact, replay: scan.replay, step: scan.step,
            reason: "清单代次 #{scan.generation} 不新于最近接收号 #{view.recv_no}，" \
                    "重放/旧清单不能抹掉更新的在账事实"
          )
          next
        end

        basis = "mlsd-absence:#{scan.artifact}"
        view.status = ABSENT
        view.basis_kind = :mlsd_absence
        view.basis_gen = scan.generation
        view.basis_recv = nil
        view.basis = basis
        view.updated_step = scan.step
        absent << name

        @journal.append(
          "absence_confirmed", key: [site, dir, name], site: site, dir: dir, name: name,
          generation: scan.generation, artifact: scan.artifact, replay: scan.replay,
          step: scan.step, basis: basis, listing_digest: digest,
          reason: "完整 MLSD 清单中无此已知文件，缺席依据可查到代次 #{scan.generation}"
        )
      end

      {
        complete: true, reconciled: true,
        known: known_names, listed: listed_names,
        seen: seen, absent: absent, suppressed: suppressed, unbooked: unbooked,
        retained: suppressed + seen, retained_keys: known_keys,
        scan: scan
      }
    end

    # 按证据流水重放视图状态（供 rebuild 使用，不再追加事件、不改账本文件）。
    def reduce_event(event)
      kind = event["kind"]
      case kind
      when "piece_applied"
        site, dir, name = event["key"]
        view = ensure_view(site, dir, name)
        view.status = PRESENT
        view.recv_no = event["recv_no"]
        view.content = event["content"]
        view.tail_mark = event["tail_mark"]
        view.basis_kind = :piece
        view.basis_recv = event["recv_no"]
        view.basis_gen = nil
        view.basis = event["basis"]
        view.updated_step = event["step"]
      when "absence_confirmed"
        site, dir, name = event["key"]
        view = ensure_view(site, dir, name)
        view.status = ABSENT
        view.basis_kind = :mlsd_absence
        view.basis_gen = event["generation"]
        view.basis_recv = nil
        view.basis = event["basis"]
        view.updated_step = event["step"]
      when "mlsd_seen"
        site, dir, name = event["key"]
        view = ensure_view(site, dir, name)
        if view.absent? && (view.basis_gen.nil? || event["generation"].to_i >= view.basis_gen)
          view.status = PRESENT
          view.basis_kind = :mlsd_seen
          view.basis_gen = event["generation"]
          view.basis = "mlsd-seen:#{event["artifact"]}"
          view.updated_step = event["step"]
        end
      end
      # 其余事件（scan_*、piece_received/stale/read_failed、absence_suppressed、
      # mode_switch、ledger_saved）只构成证据链，query 时直接挂到 trail。
    end

    private

    def seed_view(entry)
      view = InventoryView.new(site: entry.site, dir: entry.dir, name: entry.name)
      view.status = PRESENT
      view.recv_no = entry.recv_no
      view.content = entry.content
      view.tail_mark = entry.tail_mark
      view.basis_kind = :ledger
      view.basis_recv = entry.recv_no
      view.basis = "#{@ledger_source}:seed#recv#{entry.recv_no}"
      view.updated_step = "seed"
      @views[entry.key] = view
    end

    def ensure_view(site, dir, name)
      key = [site, dir, name]
      @views[key] ||= InventoryView.new(site: site, dir: dir, name: name)
    end
  end
end
