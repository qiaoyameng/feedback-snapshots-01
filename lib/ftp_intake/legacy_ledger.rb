# frozen_string_literal: true

module FtpIntake
  # 老账中的一行，字段顺序就是旧 FTP 入仓器沿用多年的六列：
  # 站点、目录、文件名、最近接收号、现行内容、尾页记号。
  class LedgerEntry
    attr_accessor :site, :dir, :name, :recv_no, :content, :tail_mark

    def initialize(site:, dir:, name:, recv_no:, content:, tail_mark:)
      @site = site
      @dir = dir
      @name = name
      @recv_no = recv_no.to_i
      @content = content.to_s
      @tail_mark = tail_mark.to_s
    end

    def key
      [site, dir, name]
    end

    def ==(other)
      other.is_a?(LedgerEntry) &&
        key == other.key &&
        recv_no == other.recv_no &&
        content == other.content &&
        tail_mark == other.tail_mark
    end

    alias eql? ==

    # 序列化为老账的一行：六列以制表符分隔，所有字段内的特殊字符都转义，
    # 保证站点/目录/文件名中即便含制表符或换行也不会破坏行帧。
    def to_row
      [
        LegacyLedger.escape(site),
        LegacyLedger.escape(dir),
        LegacyLedger.escape(name),
        recv_no.to_s,
        LegacyLedger.escape(content),
        LegacyLedger.escape(tail_mark)
      ].join(LegacyLedger::SEPARATOR)
    end
  end

  class LedgerFormatError < StandardError; end

  # 旧账的读写入口。MLSD 对账流程先把这份老账读进来，对账结束后仍按
  # 完全相同的六字段格式写回，旧的 NLST 增量作业可以直接继续使用。
  class LegacyLedger
    FIELDS = %w[site dir name recv_no content tail_mark].freeze
    SEPARATOR = "\t"

    def initialize(entries = [])
      @entries = entries.to_a
      @index = {}
      @entries.each { |entry| @index[entry.key] = entry }
    end

    attr_reader :entries

    def self.escape(value)
      value.to_s
        .gsub("\\", "\\\\")
        .gsub("\t", "\\t")
        .gsub("\r", "\\r")
        .gsub("\n", "\\n")
    end

    def self.unescape(value)
      out = String.new
      i = 0
      while i < value.length
        ch = value[i]
        if ch == "\\" && i + 1 < value.length
          case value[i + 1]
          when "t" then out << "\t"
          when "r" then out << "\r"
          when "n" then out << "\n"
          when "\\" then out << "\\"
          else out << ch << value[i + 1]
          end
          i += 2
        else
          out << ch
          i += 1
        end
      end
      out
    end

    def self.parse(text)
      entries = []
      text.each_line.with_index(1) do |line, lineno|
        raw = line.chomp("\n").chomp("\r")
        next if raw.empty?
        fields = raw.split(SEPARATOR, -1)
        if fields.size != FIELDS.size
          raise LedgerFormatError,
                "老账第 #{lineno} 行有 #{fields.size} 列，应为 #{FIELDS.size} 列：#{raw.inspect}"
        end
        site, dir, name, recv_text, content_esc, tail_esc = fields
        recv =
          begin
            Integer(recv_text, 10)
          rescue ArgumentError
            raise LedgerFormatError, "老账第 #{lineno} 行最近接收号不是整数：#{recv_text.inspect}"
          end
        entries << LedgerEntry.new(
          site: unescape(site),
          dir: unescape(dir),
          name: unescape(name),
          recv_no: recv,
          content: unescape(content_esc),
          tail_mark: unescape(tail_esc)
        )
      end
      new(entries)
    end

    def self.load(path)
      parse(File.read(path, encoding: "UTF-8"))
    end

    # 规范序列化结果：未改动的老账读入再写回必须逐字节一致。
    def to_s
      @entries.map(&:to_row).join("\n") + "\n"
    end

    def save(path)
      File.write(path, to_s, encoding: "UTF-8")
      path
    end

    def find(site, dir, name)
      @index[[site, dir, name]]
    end

    def names_in_directory(site, dir)
      @entries.select { |entry| entry.site == site && entry.dir == dir }.map(&:name)
    end

    # 按 (站点, 目录, 文件名) 原位更新；新键追加到末尾，保持老账行序稳定。
    def upsert(entry)
      existing = @index[entry.key]
      if existing
        existing.recv_no = entry.recv_no
        existing.content = entry.content
        existing.tail_mark = entry.tail_mark
      else
        @entries << entry
        @index[entry.key] = entry
      end
      entry
    end

    def each(&block)
      @entries.each(&block)
    end
  end
end
