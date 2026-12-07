# frozen_string_literal: true

require "digest"

module FtpIntake
  # 一次 MLSD 目录对账的输入。complete=false 表示清单没有走完
  # （请求失败、数据传输中断、426 等），此时绝不产出缺席结论。
  MlsdScan = Struct.new(
    :site, :dir, :generation, :step, :artifact, :run_id, :replay,
    :complete, :entries, :error, :partial_names,
    keyword_init: true
  ) do
    # 只把 type=file 的条目视作目录里的文件；. / .. / 子目录不计入文件名集合。
    def file_names
      entries
        .select { |entry| entry.respond_to?(:file?) && entry.file? }
        .map { |entry| self.class.basename(entry.pathname) }
    end

    def listing_digest
      lines = entries.map do |entry|
        facts = entry.facts.sort.map { |key, value| "#{key}=#{value}" }.join(";")
        "#{facts} #{entry.pathname}"
      end.sort
      Digest::SHA256.hexdigest(lines.join("\n"))
    end

    def self.basename(path)
      path.to_s.sub(%r{\A.*[/\\]}, "")
    end
  end

  # 用 Net::FTP 的 MLSD 对一个目录做全量对账。
  # 每次调用都发出真实的 MLSD 请求；异常被收口为“清单未完成”，
  # 由 Inventory 的完整性闸门保护旧账。
  class MlsdReconciler
    def initialize(ftp, inventory)
      @ftp = ftp
      @inventory = inventory
      @run_counter = 0
    end

    # generation：对账代次（本场景即组号 21/23；重放第 21 组时仍带 21）。
    # artifact：清单产物标识，如 "g21-A"，重放时与首次一致以便核对字节同一性。
    def reconcile(site:, dir:, generation:, step: nil, artifact: nil, replay: false)
      @run_counter += 1
      run_id = "mlsd-run-%03d" % @run_counter

      entries = []
      error = nil
      complete = true
      begin
        entries = @ftp.mlsd(dir)
      rescue Net::FTPError => e
        complete = false
        error = "#{e.class}: #{e.message.to_s.strip}"
      rescue IOError, Errno::ECONNRESET, Errno::EPIPE, SocketError => e
        complete = false
        error = "#{e.class}: #{e.message.to_s.strip}"
      end

      scan = MlsdScan.new(
        site: site,
        dir: dir,
        generation: generation,
        step: step || "g#{generation}-#{dir}",
        artifact: artifact || "g#{generation}-#{dir}",
        run_id: run_id,
        replay: replay,
        complete: complete,
        entries: entries || [],
        error: error,
        partial_names: []
      )

      report = @inventory.apply_mlsd_scan(scan)
      report[:error] = error
      report
    end
  end
end
