# frozen_string_literal: true

require 'erb'
require 'uri'

module InventoryFetch
  # One key/value pair exactly as it appears on the request line.
  #
  # +state+ keeps presence information that URL equality loses:
  #   :present  key=value (value non-empty)
  #   :empty    key=       (empty value sent)
  #   :bare     key        (no "=" sent)
  #
  # +index+ is the element's position inside its key (0-based). For repeated
  # parameters and for comma-separated arrays both encode the same positional
  # meaning, so vendor-c pairing works without relying on URL spelling.
  Param = Struct.new(:key, :value, :state, :index) do
    def present?
      state == :present
    end

    def empty?
      state == :empty
    end

    def bare?
      state == :bare
    end

    def to_h
      hash = { 'key' => key.to_s, 'state' => state.to_s, 'index' => index }
      hash['value'] = value.to_s unless state == :bare
      hash
    end
  end

  # Serializes and parses a query without discarding presence information.
  #
  # Encoding is driven by the business condition. Parsing is only applied to
  # bytes HTTParty actually placed on the request line, so a receipt can
  # never claim something different from what was sent.
  module Wire
    module_function

    def encode(pairs)
      pairs.map do |key, value|
        if value.nil?
          ERB::Util.url_encode(key.to_s)
        else
          "#{ERB::Util.url_encode(key.to_s)}=#{ERB::Util.url_encode(value.to_s)}"
        end
      end.join('&')
    end

    # +style+ is :repeat (a[]=x repeated, or a=x repeated) or :csv (a=x,y,z).
    #
    #   a        -> :bare
    #   a=       -> one :empty element
    #   a=b      -> one :present element
    #   a=b,     -> two elements: present "b", empty ""
    def parse(query, style: :repeat)
      return [] if query.nil? || query.empty?

      counts = Hash.new(0)
      query.split('&').flat_map do |part|
        if part.include?('=')
          raw_key, raw_value = part.split('=', 2)
          key = normalize_key(decode(raw_key))
          value = decode(raw_value)
          if style == :csv
            value.split(',', -1).each_with_index.map do |element, index|
              Param.new(key, element, element.empty? ? :empty : :present, index)
            end
          else
            index = counts[key]
            counts[key] += 1
            [Param.new(key, value, value.empty? ? :empty : :present, index)]
          end
        else
          key = normalize_key(decode(part))
          index = counts[key]
          counts[key] += 1
          [Param.new(key, nil, :bare, index)]
        end
      end
    end

    def normalize_key(key)
      key.end_with?('[]') ? key[0..-3] : key
    end

    def decode(value)
      URI.decode_www_form_component(value.to_s)
    rescue ArgumentError
      value.to_s
    end

    # Values sent for one key, in element order. A key sent as "a=" yields
    # [""]; a key not sent at all yields [].
    def values_for(params, key, include_bare: false)
      params.select do |param|
        param.key == key.to_s && (param.present? || param.empty? || (include_bare && param.bare?))
      end.sort_by(&:index).map { |param| param.bare? ? '' : param.value.to_s }
    end

    def presence_for(params, key)
      found = params.select { |param| param.key == key.to_s }
      return :absent if found.empty?
      return :present if found.any?(&:present?)
      return :empty if found.any?(&:empty?)

      :bare
    end
  end
end
