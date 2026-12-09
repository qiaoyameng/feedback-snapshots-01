# frozen_string_literal: true

module Dry
  module Schema
    # Key objects used by key maps
    #
    # @api public
    class Key
      extend ::Dry::Core::Cache

      EMPTY = [].freeze

      DEFAULT_COERCER = :itself.to_proc.freeze

      include ::Dry.Equalizer(:name, :coercer, :source_aliases)

      # @return [Symbol] The key identifier
      attr_reader :id

      # @return [Symbol, String, Object] The actual key name expected in an input hash
      attr_reader :name

      # @return [Proc, #call] A key name coercer function
      attr_reader :coercer

      # @return [Array<SourceAlias>] Alternative input names for the canonical key
      attr_reader :source_aliases

      # @return [Array<Symbol, String>] Authorized extra input keys passed through
      attr_reader :extra_fields

      # @api private
      def self.[](name, **opts)
        new(name, **opts)
      end

      # @api private
      def self.new(*args, **kwargs)
        fetch_or_store(args, kwargs) { super }
      end

      # @api private
      def initialize(
        id,
        name: id,
        coercer: DEFAULT_COERCER,
        source_aliases: EMPTY,
        extra_fields: EMPTY
      )
        @id = id
        @name = name
        @coercer = coercer
        @source_aliases = source_aliases.freeze
        @extra_fields = extra_fields.freeze
      end

      # @api private
      def read(source)
        return unless source.is_a?(::Hash)

        if plain?
          canonical = canonical_key(source)
          yield(source[canonical]) if canonical
          return
        end

        resolved = resolve(source)
        yield(resolved[1]) if resolved
      end

      # Whether this key needs the general alias-aware path
      #
      # @api private
      def plain?
        return @plain unless @plain.nil?

        @plain = source_aliases.empty? && extra_fields.empty?
      end

      # Whether any alias may replace an explicit canonical value
      #
      # @api private
      def overriding_aliases?
        source_aliases.any?(&:overrides?)
      end

      # Resolve the value for this key
      #
      # Resolution order is:
      #
      # 1. The canonical key as provided by the caller
      # 2. A source alias, used when the canonical key is absent
      # 3. A source alias authorized to override the canonical key
      #
      # @return [Array(Symbol, Object, Symbol), nil] chosen key, value and origin
      #
      # @api private
      def resolve(source, root: source, path: EMPTY)
        return unless source.is_a?(::Hash)

        canonical_key = canonical_key(source)

        if canonical_key
          return [canonical_key, source[canonical_key], nil] unless overriding_aliases?

          alias_hit = find_source_alias(source, root: root, path: path)

          if alias_hit && alias_override?(alias_hit, source[canonical_key])
            [alias_hit[0], alias_hit[1], alias_hit[0]]
          else
            [canonical_key, source[canonical_key], nil]
          end
        else
          alias_hit = find_source_alias(source, root: root, path: path)
          alias_hit ? [alias_hit[0], alias_hit[1], alias_hit[0]] : nil
        end
      end

      # @api private
      def accepted_names
        [
          name,
          coerced_name,
          *source_aliases.flat_map(&:accepted_names),
          *extra_fields
        ].uniq
      end

      # Authorized extras actually present in the input
      #
      # @api private
      def matched_extras(source)
        return EMPTY unless source.is_a?(::Hash)

        extra_fields.select { |extra| source.key?(extra) }
      end

      # Copy authorized extras into the target hash
      #
      # @api private
      def write_extras(source, target)
        return target if extra_fields.empty?

        matched_extras(source).each { |extra| target[coercer[extra]] = source[extra] }
        target
      end

      # Authorized and source-derived input names allowed in the input
      #
      # @api private
      def accepted_input_keys
        source_names = source_aliases.flat_map { |source_alias| source_alias.accepted_names }
        extra_names = extra_fields.flat_map { |extra| [extra, coercer[extra]] }

        [*source_names, *extra_names].uniq
      end

      # @api private
      def write(source, target, origins = nil, root = nil, path = EMPTY)
        write_with(source, target, origins, root || source, path)
      end

      # Fast path used when a key has no aliases or extras
      #
      # @api private
      def write_plain(source, target)
        return target unless source.is_a?(::Hash)

        if source.key?(name)
          target[coerced_name] = source[name]
        elsif source.key?(coerced_name)
          target[coerced_name] = source[coerced_name]
        end

        target
      end

      # @api private
      def write_with(source, target, origins, root, path)
        return target unless source.is_a?(::Hash)

        canonical_key = canonical_key(source)

        if canonical_key
          canonical_value = source[canonical_key]
          target[coerced_name] = canonical_value

          if overriding_aliases?
            alias_hit = find_alias_for(source, root: root, path: path)

            if alias_hit && alias_override?(alias_hit, canonical_value)
              target[coerced_name] = alias_hit[1]
              origins[path + [coerced_name]] = path + [alias_hit[0]] if origins
            end
          end
        else
          alias_hit = find_source_alias(source, root: root, path: path)
          return target unless alias_hit

          target[coerced_name] = alias_hit[1]

          if origins
            origins[path + [coerced_name]] = path + [alias_hit[0]]
          end
        end

        target
      end

      # @api private
      def coercible(&coercer)
        new(coercer: coercer)
      end

      # @api private
      def stringified
        new(name: name.to_s)
      end

      # @api private
      def to_dot_notation
        [name.to_s]
      end

      # Return accepted input paths, including source aliases and extras
      #
      # @api private
      def to_accepted_dot_notation
        accepted = [name.to_s]

        source_aliases.each do |source_alias|
          accepted.concat(source_alias.accepted_names.map(&:to_s))
        end

        accepted.concat(extra_fields.map(&:to_s))
        accepted.uniq
      end

      # @api private
      def new(**new_opts)
        self.class.new(
          id,
          name: name,
          coercer: coercer,
          source_aliases: source_aliases,
          extra_fields: extra_fields,
          **new_opts
        )
      end

      # @api private
      def dump
        name
      end

      # @api private
      def aliased?
        !source_aliases.empty? || !extra_fields.empty?
      end

      # @api private
      def canonical_key(source)
        if source.key?(name)
          name
        elsif source.key?(coerced_name)
          coerced_name
        end
      end

      # @api private
      def find_source_alias(source, root:, path:)
        source_aliases.each do |source_alias|
          hit = source_alias.read(source, root: root, path: path)
          return hit + [source_alias] if hit
        end

        nil
      end

      # Find an alias that may replace the canonical value without a full resolve
      #
      # @api private
      def find_alias_for(source, root:, path:)
        source_aliases.each do |source_alias|
          next unless source_alias.replaces_canonical_value?

          hit = source_alias.read(source, root: root, path: path)
          return hit + [source_alias] if hit
        end

        nil
      end

      # @api private
      def alias_override?(hit, canonical_value)
        _key, value, source_alias = hit

        case source_alias.override
        when true, :always
          true
        when :equal, :same
          !canonical_value.equal?(value) && canonical_value == value
        when :empty, :blank
          empty_value?(canonical_value)
        else
          false
        end
      end

      # @api private
      def empty_value?(value)
        value.nil? || value == "" || (value.respond_to?(:empty?) && value.empty?)
      end

      private

      # @api private
      def coerced_name
        @__coerced_name__ ||= coercer[name]
      end

      # A specialized key type which handles nested hashes
      #
      # @api private
      class Hash < self
        include ::Dry.Equalizer(:name, :members, :coercer, :source_aliases)

        # @api private
        attr_reader :members

        # @api private
        def initialize(id, members:, **opts)
          super(id, **opts)
          @members = members
        end

        # @api private
        def read(source)
          return unless source.is_a?(::Hash)
          return super unless plain_tree?

          canonical = canonical_key(source)
          yield(source[canonical]) if canonical
        end

        # @api private
        def write(source, target, origins = nil, root = nil, path = EMPTY)
          return write_plain(source, target) if plain_tree?

          write_with(source, target, origins, root || source, path)
        end

        # @api private
        def plain_tree?
          plain? && members.plain_tree?
        end

        # @api private
        def write_plain(source, target)
          return target unless source.is_a?(::Hash)

          child =
            if source.key?(name)
              source[name]
            elsif source.key?(coerced_name)
              source[coerced_name]
            else
              return target
            end

          target[coerced_name] =
            child.is_a?(::Hash) ? members.write(child, {}) : child

          target
        end

        # @api private
        def write_with(source, target, origins, root, path)
          resolved = resolve(source, root: root, path: path)
          return target unless resolved

          _key, value, origin = resolved
          child_path = path + [coerced_name]

          child_target =
            if value.is_a?(::Hash)
              members.write_with(value, {}, origins, root, child_path)
            else
              value
            end

          target[coerced_name] = child_target

          if origins && origin
            origins[child_path] = path + [origin]
          end

          write_extras(source, target)
        end

        # @api private
        def coercible(&coercer)
          new(coercer: coercer, members: members.coercible(&coercer))
        end

        # @api private
        def stringified
          new(name: name.to_s, members: members.stringified)
        end

        # @api private
        def to_dot_notation
          members.flat_map(&:to_dot_notation).map { |path| [name, path].join(DOT) }
        end

        # @api private
        def to_accepted_dot_notation
          names = to_accepted_prefixes
          members_paths = members.flat_map(&:to_accepted_dot_notation)

          names.product(members_paths).map { |prefix, path| [prefix, path].join(DOT) }
        end

        # @api private
        def to_accepted_prefixes
          accepted = [name.to_s]

          source_aliases.each do |source_alias|
            accepted.concat(source_alias.accepted_names.map(&:to_s))
          end

          accepted.concat(extra_fields.map(&:to_s))
          accepted.uniq
        end

        # @api private
        def dump
          {name => members.map(&:dump)}
        end
      end

      # A specialized key type which handles nested arrays
      #
      # @api private
      class Array < self
        include ::Dry.Equalizer(:name, :member, :coercer, :source_aliases)

        attr_reader :member

        # @api private
        def initialize(id, member:, **opts)
          super(id, **opts)
          @member = member
        end

        # @api private
        def write(source, target, origins = nil, root = nil, path = EMPTY)
          return write_plain(source, target) if plain_tree?

          write_with(source, target, origins, root || source, path)
        end

        # @api private
        def plain_tree?
          plain? && member.respond_to?(:plain_tree?) && member.plain_tree?
        end

        # @api private
        def write_plain(source, target)
          return target unless source.is_a?(::Hash)

          value =
            if source.key?(name)
              source[name]
            elsif source.key?(coerced_name)
              source[coerced_name]
            else
              return target
            end

          target[coerced_name] =
            if value.is_a?(::Array)
              value.map { |element|
                element.is_a?(::Hash) ? member.write(element, {}, nil, element, EMPTY) : element
              }
            else
              value
            end

          target
        end

        # @api private
        def write_with(source, target, origins, root, path)
          resolved = resolve(source, root: root, path: path)
          return target unless resolved

          _key, value, origin = resolved

          if value.is_a?(::Array)
            child_target = value.each_with_index.map { |element, index|
              next element unless element.is_a?(::Hash)

              child_path = path + [coerced_name, index]
              member.write_with(element, {}, origins, root, child_path)
            }
          else
            child_target = value
          end

          target[coerced_name] = child_target

          if origins && origin
            origins[path + [coerced_name]] = path + [origin]
          end

          write_extras(source, target)
        end

        # @api private
        def coercible(&coercer)
          new(coercer: coercer, member: member.coercible(&coercer))
        end

        # @api private
        def stringified
          new(name: name.to_s, member: member.stringified)
        end

        # @api private
        def to_dot_notation
          member.to_dot_notation.map { |path| [:"#{name}[]", path].join(DOT) }
        end

        # @api private
        def to_accepted_dot_notation
          names = to_accepted_prefixes
          member_paths = member.to_accepted_dot_notation

          names.product(member_paths).map { |prefix, path|
            [:"#{prefix}[]", path].join(DOT)
          }
        end

        # @api private
        def to_accepted_prefixes
          accepted = [name]

          source_aliases.each do |source_alias|
            accepted.concat(source_alias.accepted_names)
          end

          accepted.concat(extra_fields)
          accepted.uniq
        end

        # @api private
        def dump
          [name, member.dump]
        end
      end
    end
  end
end
