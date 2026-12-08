# frozen_string_literal: true

require "digest"
require "json"

module Backfill
  # Canonical content hashing shared by the pipeline (which stamps stored
  # records) and the diagnostic (which compares stored records against the
  # actual signed materials). Value-equality is never used for identity:
  # only this hash over the full signed payload decides whether the stored
  # row is the one that was genuinely issued.
  module Hashing
    module_function

    def content_hash(record)
      Digest::SHA256.hexdigest(JSON.generate(normalize(record)))
    end

    def normalize(obj)
      case obj
      when Hash
        obj.each_with_object({}) { |(k, v), h| h[k.to_s] = normalize(v) }.sort.to_h
      when Array
        obj.map { |e| normalize(e) }
      else
        obj
      end
    end
  end
end
