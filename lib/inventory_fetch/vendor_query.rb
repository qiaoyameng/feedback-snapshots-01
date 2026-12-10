# frozen_string_literal: true

module InventoryFetch
  # Builds the query hash for one unit of requirements.
  #
  #   a: category=x&category=y, intersected by the vendor
  #   b: category=x&category=y, unioned by the vendor
  #   c: category=x,y&date=d1,d2, zipped by position
  #
  # For c an unsent date is expressed by a shorter date array, never by "".
  module VendorQuery
    module_function

    def build(vendor, requirements)
      case vendor.to_s
      when 'a' then intersection(requirements)
      when 'b' then union(requirements)
      when 'c' then pairs(requirements)
      else raise ArgumentError, "unknown vendor #{vendor.inspect}"
      end
    end

    def intersection(requirements)
      categories = requirements.flat_map(&:categories).uniq.sort
      raise ArgumentError, 'an intersection needs at least one category' if categories.empty?

      { category: categories }
    end

    def union(requirements)
      categories = requirements.flat_map(&:categories).uniq.sort
      raise ArgumentError, 'a union needs at least one category' if categories.empty?

      { category: categories }
    end

    def pairs(requirements)
      entries = requirements.map(&:pair).uniq
      raise ArgumentError, 'a pair request needs at least one pair' if entries.empty?

      # Dated entries must occupy the prefix: the date array is zipped with
      # category positions, and an unsent date is represented by a category
      # that sits past the end of the dates. Sorting by category alone would
      # put an unsent category among dated ones and shift every pairing.
      dated = entries.reject { |(_category, date)| date == Condition::UNSENT }
                           .sort_by { |category, date| [category.to_s, date.to_s] }
      unsent = entries.select { |(_category, date)| date == Condition::UNSENT }
                      .sort_by { |category, _date| category.to_s }
      entries = dated + unsent

      query = { category: entries.map(&:first) }
      query[:date] = dated.map { |(_category, date)| date } unless dated.empty?
      query
    end
  end
end
