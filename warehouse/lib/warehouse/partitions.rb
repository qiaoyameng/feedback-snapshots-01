# frozen_string_literal: true

require "json"
require "fileutils"

module Warehouse
  # Day-scoped, generation-scoped shards. A single slot/date change touches
  # exactly one shard file; a month replay touches all of them.
  module Partitions
    module_function

    def shard_name(kind, day, generation)
      "shards/#{kind}-#{generation}-#{day}.jsonl"
    end

    def write_shard(root, kind:, day:, generation:, records:)
      FileUtils.mkdir_p(File.join(root, "shards"))
      target = File.join(root, shard_name(kind, day, generation))
      File.open("#{target}.tmp", "w") do |file|
        records.each do |record|
          file.write(JSON.generate(record))
          file.write("\n")
        end
      end
      File.rename("#{target}.tmp", target)
      target
    end

    def read_shard(root, kind:, day:, generation:)
      path = File.join(root, shard_name(kind, day, generation))
      return [[], 0] unless File.exist?(path)

      raw = File.read(path)
      records = raw.each_line.filter_map { |line| JSON.parse(line) unless line.strip.empty? }
      [records, raw.bytesize]
    end
  end
end
