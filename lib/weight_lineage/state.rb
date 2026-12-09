# frozen_string_literal: true

require 'json'
require 'fileutils'

module WeightLineage
  class RunState
    SCHEMA = 'weight_lineage_state/1'

    attr_reader :out_dir, :path, :data

    def initialize(out_dir)
      @out_dir = out_dir
      @path = File.join(out_dir, 'state.json')
      FileUtils.mkdir_p(out_dir)
      @data = load
    end

    def self.load_or_new(out_dir)
      new(out_dir)
    end

    def files
      @data['files'] ||= {}
    end

    def parsed_cache
      @data['parsed'] ||= {}
    end

    def determinations
      @data['determinations'] ||= {}
    end

    def history
      @data['history'] ||= []
    end

    def runs
      @data['runs'] ||= []
    end

    def remember_file(relative_path, absolute_path, digest)
      stat = File.stat(absolute_path) if File.file?(absolute_path)
      files[relative_path] = {
        'sha256' => digest,
        'size' => stat&.size,
        'mtime' => stat&.mtime&.iso8601
      }
    end

    def store_parsed(digest, record)
      parsed_cache[digest] = record
    end

    def cached_determination(key)
      determinations[key]
    end

    def store_determination(key, determination_hash)
      determinations[key] = determination_hash
    end

    def append_history(entry)
      history << entry
    end

    def record_run(run_summary)
      runs << run_summary
    end

    def save!
      @data['schema'] = SCHEMA
      @data['updated_at'] = Time.now.utc.iso8601
      File.write(path, JSON.pretty_generate(@data))
    end

    private

    def load
      if File.file?(path)
        JSON.parse(File.read(path))
      else
        {
          'schema' => SCHEMA,
          'created_at' => Time.now.utc.iso8601,
          'files' => {},
          'parsed' => {},
          'determinations' => {},
          'history' => [],
          'runs' => []
        }
      end
    rescue JSON::ParserError
      backup = "#{path}.corrupt-#{Time.now.to_i}"
      FileUtils.cp(path, backup)
      { 'schema' => SCHEMA, 'files' => {}, 'parsed' => {}, 'determinations' => {}, 'history' => [], 'runs' => [] }
    end
  end
end
