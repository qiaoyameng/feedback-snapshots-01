# frozen_string_literal: true

module HTTParty
  # Helpers for the media type that was actually in effect for a response.
  module Mimetype
    FORMAT_TYPES = {
      xml: 'application/xml',
      json: 'application/json',
      csv: 'text/csv',
      html: 'text/html',
      plain: 'text/plain'
    }.freeze

    # Returns the base media type without parameters, lowercased, or nil.
    def self.extract(content_type)
      return nil if content_type.nil?

      value = content_type.to_s.split(';', 2).first.to_s.strip
      value.empty? ? nil : value.downcase
    end

    def self.for_format(format)
      FORMAT_TYPES[format.to_s.to_sym]
    end
  end
end
