require "json"
require "digest"
require "fileutils"
require "time"

module DailyReport
  class ScenarioError < StandardError; end
  class EvidenceConflict < ScenarioError; end
  class ArchiveTampered < ScenarioError; end

  module Support
    module_function

    def load_json(path)
      JSON.parse(File.binread(path))
    end

    def write_json(path, object)
      FileUtils.mkdir_p(File.dirname(path))
      File.binwrite(path, JSON.pretty_generate(object, ascii_only: false) + "\n")
      path
    end

    def serialize_json(object)
      JSON.pretty_generate(object, ascii_only: false) + "\n"
    end

    def sha256_hex(content)
      Digest::SHA256.hexdigest(content)
    end

    def sha256_file(path)
      Digest::SHA256.file(path).hexdigest
    end

    def parse_time(value)
      Time.iso8601(value)
    rescue ArgumentError
      Time.parse(value)
    end

    def iso8601(value)
      parse_time(value).iso8601
    end

    def haversine_km(lat1, lng1, lat2, lng2)
      radius_km = 6371.0
      rad = ->(deg) { deg * Math::PI / 180.0 }
      dlat = rad.call(lat2 - lat1)
      dlng = rad.call(lng2 - lng1)
      a = Math.sin(dlat / 2)**2 +
          Math.cos(rad.call(lat1)) * Math.cos(rad.call(lat2)) *
          Math.sin(dlng / 2)**2
      2 * radius_km * Math.asin(Math.sqrt(a))
    end

    def digest_short(value)
      sha256_hex(value)[0, 12]
    end

    def short_hash(value, length = 12)
      value.to_s[0, length]
    end
  end
end
