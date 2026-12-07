# frozen_string_literal: true

module FtpIntake
  # 旧 FTP 入仓增量入口：NLST 取目录文件名，再逐件 RETR 读取；
  # 只有真正读到并成功解析的来件才允许改账。
  #
  # 它直接使用 MLSD 迁移阶段交回的同一份六字段老账：
  # 库存行（站点/目录/文件名）与断点（最近接收号 + 尾页记号）全部复用，
  # 切回 NLST 时不需要重建任何状态。
  class NlstImporter
    def initialize(ftp, inventory, ledger)
      @ftp = ftp
      @inventory = inventory
      @ledger = ledger
    end

    # 对一个目录跑一遍旧增量作业：NLST -> 逐件 RETR -> 按接收号断点入账 ->
    # 以相同六字段格式把老账写回。
    def import_directory(site:, dir:, step:, group: nil)
      listed = @ftp.nlst(dir)
      names = listed
              .map { |line| normalize_name(dir, line) }
              .reject { |name| name.empty? || name == "." || name == ".." }

      results = names.map do |name|
        remote = remote_path(dir, name)
        read_and_apply(site, dir, name, remote, step, group || step)
      end

      @inventory.save_ledger
      @inventory.note(
        "ledger_saved", site: site, dir: dir, step: step,
        format: "legacy-six-field-tsv", rows: @ledger.entries.size
      )

      { dir: dir, listed: listed, names: names, results: results }
    end

    private

    def read_and_apply(site, dir, name, remote, step, group)
      # RETR 走二进制通道，分块是 ASCII-8BIT 字节；先按字节累积，
      # 读完后再按来件封装的 UTF-8 文本解析，避免编码混用。
      buffer = String.new.force_encoding(Encoding::ASCII_8BIT)
      begin
        @ftp.retrbinary("RETR #{remote}", 4096) do |chunk|
          buffer << chunk
        end
      rescue StandardError => e
        return @inventory.record_read_failure(
          site, dir, name, step, error: "#{e.class}: #{e.message.to_s.strip}"
        ).merge(name: name, remote: remote)
      end

      piece =
        begin
          PieceEnvelope.parse(buffer.force_encoding(Encoding::UTF_8))
        rescue PieceFormatError => e
          return @inventory.record_read_failure(
            site, dir, name, step, error: "parse: #{e.message}"
          ).merge(name: name, remote: remote)
        end

      outcome = @inventory.apply_piece(
        site, dir, name,
        recv_no: piece.recv_no,
        content: piece.body,
        tail_mark: piece.tail_mark,
        step: step,
        group: group
      )
      outcome.merge(name: name, remote: remote, read_bytes: buffer.bytesize,
                    tail_mark: piece.tail_mark)
    end

    # 服务器 NLST 可能回裸文件名（x），也可能带回目录前缀（A/x），
    # 统一成相对于扫描目录的文件名；子目录路径原样保留。
    def normalize_name(dir, listed_name)
      name = listed_name.to_s.strip.sub(%r{\A\./}, "")
      clean_dir = dir.to_s.strip.sub(%r{\A/}, "").sub(%r{/\z}, "")
      prefix = "#{clean_dir}/"
      name = name[prefix.length..] if !clean_dir.empty? && name.start_with?(prefix)
      name
    end

    def remote_path(dir, name)
      clean_dir = dir.to_s.strip.sub(%r{\A/}, "").sub(%r{/\z}, "")
      if name.include?("/")
        name
      else
        "#{clean_dir}/#{name}"
      end
    end
  end
end
