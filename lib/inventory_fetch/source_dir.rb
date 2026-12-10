# frozen_string_literal: true

require 'json'
require 'net/http'
require 'fileutils'

module InventoryFetch
  class MissingReplayError < StandardError; end

  # A local, replayable source tree for one vendor.
  #
  # manifest.json:
  #   {
  #     "responses": [
  #       { "path": "/items?category=a,b&date=x", "file": "bodies/<sha>.json", "status": 200 }
  #     ]
  #   }
  #
  # +path+ must be the exact request line HTTParty emitted. Replay matches it
  # byte-for-byte and fails loudly otherwise, so evidence can be recomputed
  # from (actual request line, source directory) alone.
  class SourceDir
    Entry = Struct.new(:path, :file, :status, keyword_init: true)

    attr_reader :root

    def initialize(root)
      @root = root
      @manifest_path = File.join(root, 'manifest.json')
      @manifest = File.exist?(@manifest_path) ? JSON.parse(File.read(@manifest_path)) : { 'responses' => [] }
    end

    def entries
      @entries ||= @manifest.fetch('responses').map do |entry|
        Entry.new(path: entry.fetch('path'), file: entry.fetch('file'), status: entry.fetch('status', 200))
      end
    end

    # Which serializer produced this directory's request lines. Needed to
    # parse "a=b,c" as two elements (json) rather than one (rails).
    def normalizer
      @manifest['normalizer']
    end

    def find(path)
      entries.find { |entry| entry.path == path }
    end

    def responder
      source = self
      lambda do |raw|
        entry = source.find(raw.path)
        raise MissingReplayError, "no replay entry for #{raw.path.inspect} under #{source.root}" unless entry

        body = File.read(File.join(source.root, entry.file))
        response = Net::HTTPResponse::CODE_TO_OBJ.fetch(entry.status.to_s).new('1.1', entry.status.to_s, 'OK')
        response['content-type'] = 'application/json'
        response.instance_variable_set(:@body, body)
        response.instance_variable_set(:@read, true)
        response
      end
    end
  end

  # Writes source directories. Used by the record command: it runs the same
  # Execution as replay, but stores the response it computed.
  class SourceWriter
    attr_reader :root

    def initialize(root, normalizer: nil)
      @root = root
      @normalizer = normalizer
    end

    def respond(path, payload)
      FileUtils.mkdir_p(File.join(root, 'bodies'))
      body = JSON.generate(payload)
      digest = Digest::SHA256.hexdigest(path + "\u0000#{Digest::SHA256.hexdigest(body)}")
      file = "bodies/#{digest}.json"
      File.write(File.join(root, file), body)
      manifest = if File.exist?(File.join(root, 'manifest.json'))
                   JSON.parse(File.read(File.join(root, 'manifest.json')))
                 else
                   { 'responses' => [] }
                 end
      manifest['normalizer'] = @normalizer if @normalizer
      manifest['responses'] << { 'path' => path, 'file' => file, 'status' => 200 } unless manifest['responses'].any? do |entry|
        entry['path'] == path
      end
      File.write(File.join(root, 'manifest.json'), JSON.pretty_generate(manifest))
      body
    end
  end

  # Append-only receipt history. A repair never overwrites the original.
  class ReceiptStore
    attr_reader :path

    def initialize(path)
      @path = path
      FileUtils.mkdir_p(File.dirname(path))
      File.write(path, '') unless File.exist?(path)
    end

    def all
      return [] unless File.exist?(path)

      File.readlines(path).reject { |line| line.strip.empty? }.map { |line| Receipt.from_h(JSON.parse(line)) }
    end

    def append(receipt)
      File.open(path, 'a') { |file| file.puts(JSON.generate(receipt.to_h)) }
      receipt
    end
  end
end
