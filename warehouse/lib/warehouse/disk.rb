# frozen_string_literal: true

require "json"
require "fileutils"

module Warehouse
  # Filesystem helpers for the "what did we actually write" question. The
  # store keeps the file bytes on disk untouched on purpose: an interrupted
  # operation must be observable exactly as a restart would see it.
  class Disk
    attr_reader :root

    def initialize(root)
      @root = root
      FileUtils.mkdir_p(root)
    end

    def exist?(relative)
      File.exist?(path(relative))
    end

    def path(relative)
      File.join(@root, relative)
    end

    def write(relative, payload, indent: true)
      target = path(relative)
      FileUtils.mkdir_p(File.dirname(target))
      tmp = "#{target}.tmp-#{Process.pid}-#{rand(1_000)}"
      File.write(tmp, indent ? JSON.pretty_generate(payload) : JSON.generate(payload))
      File.rename(tmp, target)
      target
    end

    def read(relative)
      JSON.parse(File.read(path(relative)))
    end

    def delete(relative)
      File.delete(path(relative)) if exist?(relative)
    end

    def glob(prefix)
      Dir[path("#{prefix}*")].sort.map { |file_path| file_path.delete_prefix("#{@root}/") }
    end

    def names(prefix)
      glob(prefix).map { |relative| File.basename(relative) }
    end

    def bytes(relative)
      exist?(relative) ? File.size(path(relative)) : 0
    end
  end
end
