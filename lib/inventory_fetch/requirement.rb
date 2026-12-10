# frozen_string_literal: true

module InventoryFetch
  # The atomic things a receipt can prove and a batch can require.
  #
  #   a: one requirement per category set (the intersection)
  #   b: one requirement per category set (the union)
  #   c: one requirement per category/date pair (positional)
  #
  # A Unit is one physical request worth of requirements. It also declares
  # which requirements the request actually proves; a split intersection
  # carries requirements but proves none of the originals.
  Requirement = Struct.new(:id, :condition_id, :vendor, :match, keyword_init: true) do
    def categories
      Array(match['categories']).map(&:to_s)
    end

    def operator
      match['operator'] || (vendor == 'a' ? 'intersection' : 'union')
    end

    def pair
      raise TypeError, "#{id} is not a c requirement" unless vendor == 'c'

      raw = Array(match['pairs']).first
      category = raw.fetch('category').to_s
      date = raw.key?('date') && !raw['date'].nil? ? raw['date'].to_s : Condition::UNSENT
      [category, date]
    end

    def groups
      return [id] unless vendor == 'c'

      category, date = pair
      [Condition.group_key(category, date)]
    end

    def signature
      if vendor == 'c'
        category, date = pair
        "#{vendor}\u0001#{category}\u0001#{date}"
      else
        "#{vendor}\u0001#{operator}\u0001#{categories.sort.join("\u0001")}"
      end
    end

    def to_h
      { 'id' => id, 'condition_id' => condition_id, 'vendor' => vendor, 'match' => match }
    end
  end

  Unit = Struct.new(:vendor, :requirements, :proves_requirement_ids, :reason, :cost, keyword_init: true) do
    def ids
      requirements.map(&:id)
    end

    def groups
      requirements.flat_map(&:groups)
    end

    def to_h
      {
        'vendor' => vendor,
        'requirement_ids' => ids,
        'proves_requirement_ids' => proves_requirement_ids,
        'groups' => groups,
        'reason' => reason,
        'cost' => cost
      }
    end
  end
end
