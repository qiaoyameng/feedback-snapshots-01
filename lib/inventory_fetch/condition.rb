# frozen_string_literal: true

module InventoryFetch
  # A business condition from the inventory team's list, before any vendor
  # request exists.
  #
  #   vendor a: one condition is the intersection of its categories
  #   vendor b: one condition is the union of its categories
  #   vendor c: one condition is a set of category/date pairs, paired by position
  #
  # For c, a nil date (:unsent) and an empty-string date ("") are different
  # filters, so they get different group keys and must never be merged.
  class Condition
    UNSENT = :unsent

    attr_reader :id, :vendor, :categories, :pairs, :note

    def self.group_key(category, date)
      case date
      when UNSENT then "#{category}@~"
      when '' then "#{category}@="
      else "#{category}@#{date}"
      end
    end

    def self.parse(id, data)
      vendor = data['vendor'].to_s
      common = { id: id, vendor: vendor, note: data['note'] }
      if vendor == 'c'
        pairs = data.fetch('pairs').map do |pair|
          category = pair.fetch('category').to_s
          date = pair.key?('date') && !pair['date'].nil? ? pair['date'].to_s : UNSENT
          [category, date]
        end
        new(**common, pairs: pairs)
      else
        new(**common, categories: data.fetch('categories'))
      end
    end

    def initialize(id:, vendor:, categories: nil, pairs: nil, note: nil)
      @id = id.to_s
      @vendor = vendor.to_s
      @note = note
      if @vendor == 'c'
        raise ArgumentError, "#{@id}: vendor c needs pairs" if pairs.nil?

        @pairs = pairs.map { |category, date| [category.to_s, date == UNSENT || date.nil? ? UNSENT : date.to_s] }
        @categories = @pairs.map(&:first)
      else
        raise ArgumentError, "#{@id}: vendor #{@vendor} needs categories" if categories.nil?

        @categories = categories.map(&:to_s)
        @pairs = nil
      end
    end

    def c?
      vendor == 'c'
    end

    # The units a response must report. For a/b that is the condition itself;
    # for c it is one key per pair.
    def groups
      return pairs.map { |category, date| self.class.group_key(category, date) } if c?

      [id]
    end

    # Canonical order for c: dated pairs first. Vendor c zips categories with a
    # date array that only covers the prefix, so an unsent date can only be
    # expressed by a category placed past the end of the dates.
    def canonical_pairs
      raise TypeError, "#{id} is not a c condition" unless c?

      dated = pairs.reject { |(_category, date)| date == UNSENT }
      unsent = pairs.select { |(_category, date)| date == UNSENT }
      dated.sort_by { |category, date| [category, date.to_s] } + unsent.sort_by { |category, _date| category }
    end

    def signature
      @signature ||= if c?
        canonical_pairs.map { |category, date| "#{category}\u0001#{date}" }.join("\u0002")
      else
        "#{vendor}\u0001#{categories.sort.uniq.join("\u0001")}"
      end
    end

    def to_h
      base = { 'id' => id, 'vendor' => vendor }
      base['note'] = note if note
      if c?
        base.merge('pairs' => pairs.map { |category, date| { 'category' => category, 'date' => date == UNSENT ? nil : date } })
      else
        base.merge('categories' => categories)
      end
    end
  end
end
