# frozen_string_literal: true

require "json"
require "time"

module FtpIntake
  # 只追加的证据流水（JSONL）。库存的每一个结论——清单走完、清单中断、
  # 缺席确认、旧件抑制、来件入账/判旧、模式切换——都在这里留下依据，
  # 也供全新进程按同一份库存查询重建状态。
  class EvidenceJournal
    def initialize(path = nil)
      @path = path
      @events = []
      if path && File.exist?(path)
        File.readlines(path, encoding: "UTF-8", chomp: true).each do |line|
          next if line.empty?
          @events << JSON.parse(line)
        end
      end
    end

    attr_reader :path

    def append(kind, **fields)
      event = {
        "log_seq" => @events.size + 1,
        "at" => Time.now.utc.iso8601,
        "kind" => kind
      }
      fields.each { |key, value| event[key.to_s] = value }
      @events << event
      if @path
        File.open(@path, "a", encoding: "UTF-8") do |file|
          file.puts(JSON.generate(event))
        end
      end
      event
    end

    def events
      @events.dup
    end

    def for_key(site, dir, name)
      key = [site, dir, name]
      @events.select { |event| event["key"] == key }
    end

    def for_directory(site, dir)
      @events.select { |event| event["site"] == site && event["dir"] == dir }
    end
  end
end
