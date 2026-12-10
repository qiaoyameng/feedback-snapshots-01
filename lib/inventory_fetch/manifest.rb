# frozen_string_literal: true

module InventoryFetch
  # The manifest: the inventory team's conditions, the batches they are split
  # into (each with a physical-request budget and candidate requests), and
  # where replayable sources live.
  #
  # Requirements are what a receipt can prove and a batch can require:
  #   a/b: one requirement per condition (intersection or union)
  #   c:   one requirement per category/date pair (positional)
  #
  # Units are the candidate physical requests. Each unit declares which
  # requirements sending it proves, so a split intersection or a stale cache
  # cannot silently claim coverage it does not have.
  class Manifest
    attr_reader :conditions, :batches, :vendors, :source_dirs, :root

    def self.load(path)
      new(JSON.parse(File.read(path)), root: File.dirname(File.expand_path(path)))
    end

    def initialize(data = nil, root: nil, **keywords)
      data = (data || {}).merge(keywords)
      @root = root
      @vendors = data.fetch('vendors')
      @source_dirs = data['source_dirs'] || {}
      @conditions = data.fetch('conditions').map { |id, condition| Condition.parse(id, condition) }
      @batches = data.fetch('batches', [])
    end

    def condition(id)
      conditions.find { |condition| condition.id == id.to_s }
    end

    def requirements_for(condition)
      if condition.c?
        condition.pairs.map do |category, date|
          Requirement.new(
            id: "#{condition.id}:#{Condition.group_key(category, date)}",
            condition_id: condition.id,
            vendor: condition.vendor,
            match: { 'pairs' => [{ 'category' => category, 'date' => date == Condition::UNSENT ? nil : date }] }
          )
        end
      else
        [Requirement.new(
          id: condition.id,
          condition_id: condition.id,
          vendor: condition.vendor,
          match: { 'categories' => condition.categories,
                   'operator' => condition.vendor == 'a' ? 'intersection' : 'union' }
        )]
      end
    end

    def all_requirements
      @all_requirements ||= conditions.flat_map { |condition| requirements_for(condition) }
    end

    def requirements_for_condition(condition_id)
      requirements_for(condition(condition_id))
    end

    def requirements_for_batch(batch_id)
      batch = self.batch(batch_id)
      raise ArgumentError, "unknown batch #{batch_id.inspect}" unless batch

      ids = Array(batch['requirement_ids']).map(&:to_s)
      return all_requirements.select { |req| ids.include?(req.id) } if ids.any?

      Array(batch['condition_ids']).flat_map { |condition_id| requirements_for_condition(condition_id) }
    end

    def batch(batch_id)
      batches.find { |batch| batch['id'].to_s == batch_id.to_s }
    end

    def units_for_batch(batch)
      Array(batch['units']).map do |unit|
        ids = Array(unit['requirement_ids']).map(&:to_s)
        reqs = all_requirements.select { |req| ids.include?(req.id) }
        proves = Array(unit['proves_requirement_ids'] || ids).map(&:to_s)
        Unit.new(
          vendor: unit['vendor'].to_s,
          requirements: reqs,
          proves_requirement_ids: proves,
          reason: unit['reason'] || 'declared unit',
          cost: unit.fetch('cost', 1)
        )
      end
    end

    def base_uri(vendor)
      vendors.fetch(vendor.to_s).fetch('base_uri')
    end

    def items_path(vendor)
      vendors.fetch(vendor.to_s).fetch('items_path')
    end

    def normalizer(vendor)
      vendors.fetch(vendor.to_s)['normalizer']
    end

    def source_dir(vendor)
      dir = source_dirs.fetch(vendor.to_s)
      root ? File.expand_path(dir, root) : dir
    end
  end
end
