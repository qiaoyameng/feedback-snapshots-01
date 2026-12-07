# frozen_string_literal: true

module ColumnSourceRegression
  # Generic-ish column provenance tracer for the daily-settlement query shape:
  #
  #   left_dataset.select(pos1, date(col_a).as(:day), ...)
  #   right_dataset.select(pos1, date(col_b).as(:day), ...)
  #   union = left.union(right, all: true, from_self: false)
  #   outer = union.from_self(alias: :merged)
  #   outer.where(merged.batch_no => param)
  #        .select(merged.day.as(:display_day), count(*).as(:n))
  #        .group(merged.day)
  #
  # It walks Sequel's own expression/dataset objects (not a hand-written SQL
  # parser), peels `from_self` subquery layers, maps UNION ALL output columns
  # positionally back to each arm's projection, unwraps aliases and functions
  # such as `date(...)`, and separates filter columns from group-by columns.
  #
  # The optional +catalog+ duck-types:
  #   kind_of(relation)                 -> "table" | "view" | nil
  #   columns_of(relation)             -> [String, ...] public columns
  #   definition_available?(relation)  -> bool (false for deployed views whose
  #                                       dictionary only has the projection)
  #
  # The tracer never reads sqlite_master itself; evidence depth is therefore
  # exactly the evidence the data dictionary has.
  class ColumnSourceTracer
    UNION_COMPOUND_OPS = %i[union intersect except].freeze

    def initialize(catalog: nil)
      @catalog = catalog
    end

    # Trace every output column of +dataset+ (the final outer dataset).
    # Returns a plain hash suitable for reporting/assertions.
    def trace(dataset)
      root = Layer.new(dataset)
      outputs = dataset.opts[:select].each_with_index.map do |item, index|
        name = output_name(item, index, root)
        {
          "output" => name,
          "expression_sql" => literal(dataset, item),
          "sources" => resolve_expression(root, item),
          "position" => index
        }
      end

      {
        "sql" => dataset.sql,
        "outputs" => outputs,
        "filters" => extract_filters(root, dataset.opts[:where], dataset),
        "group_by" => (dataset.opts[:group] || []).map do |group_expr|
          { "expression_sql" => literal(dataset, group_expr),
            "sources" => resolve_expression(root, group_expr) }
        end
      }
    end

    # Trace the merged UNION column at zero-based positional +position+ of a
    # compound dataset (e.g. the dataset returned by Dataset#union with
    # from_self: false). Useful for variant self-comparison: swapping two
    # arm expressions moves the provenance of that positional slot.
    def trace_position(dataset, position)
      layer = Layer.new(dataset)
      resolve_output_position(layer, position)
    end

    # Canonical, order-stable signature for a leaf source hash.
    def self.leaf_signature(leaf)
      case leaf["kind"]
      when "constant"
        "CONST(#{leaf["value"].inspect})"
      when "aggregate_star"
        "AGG(#{Array(leaf["transforms"]).join(">")}(*))"
      else
        signature = "#{leaf["relation"]}.#{leaf["column"]}"
        transforms = Array(leaf["transforms"])
        signature += "[#{transforms.join(">")}]" unless transforms.empty?
        signature += "{#{leaf["resolution"]}}" if leaf["resolution"] == "view_public_column_unresolved"
        signature
      end
    end

    def self.signatures(leaves)
      Array(leaves).map { |leaf| leaf_signature(leaf) }
    end

    private

    # A SELECT layer: one Dataset with its projection and FROM sources.
    class Layer
      attr_reader :dataset

      def initialize(dataset)
        @dataset = dataset
      end

      def select_items
        @select_items ||= Array(dataset.opts[:select]).map do |item|
          [output_name_for(item), item]
        end
      end

      def output_name_for(item)
        case item
        when Sequel::SQL::AliasedExpression
          item.alias ? item.alias.to_s : nil
        when Symbol
          item.to_s
        when Sequel::SQL::Identifier
          item.value.to_s
        when Sequel::SQL::QualifiedIdentifier
          item.column.to_s
        else
          nil
        end
      end

      def from_sources
        @from_sources ||= Array(dataset.opts[:from]).map { |entry| Source.build(entry) }
      end

      def find_source(qualifier)
        return nil if qualifier.nil?
        key = qualifier.to_s
        from_sources.find { |source| source.alias_name == key || source.relation == key }
      end

      def single_base_source
        bases = from_sources.select { |source| source.is_a?(BaseSource) }
        bases.first if bases.length == 1
      end

      def compound?
        compounds = dataset.opts[:compounds]
        compounds.is_a?(Array) && !compounds.empty? &&
          compounds.all? { |entry| entry.is_a?(Array) }
      end

      # Ordered arm layers: the receiver projection is the left arm, then the
      # datasets carried by each compound entry.
      def compound_layers
        return [self] unless compound?
        arms = [self]
        dataset.opts[:compounds].each do |entry|
          arm_dataset = entry[1]
          arms << Layer.new(arm_dataset) if arm_dataset.is_a?(Sequel::Dataset)
        end
        arms
      end

      def compound_all?
        dataset.opts[:compounds]&.all? { |entry| entry[2] }
      end
    end

    # A normalized FROM entry.
    class Source
      attr_reader :alias_name

      def self.build(entry)
        case entry
        when Sequel::SQL::AliasedExpression
          expression = entry.expression
          alias_name = entry.alias ? entry.alias.to_s : infer_name(expression)
          if expression.is_a?(Sequel::Dataset)
            SubquerySource.new(alias_name, Layer.new(expression))
          else
            relation = infer_name(expression)
            BaseSource.new(relation, alias_name || relation)
          end
        when Symbol
          BaseSource.new(entry.to_s, entry.to_s)
        when Sequel::SQL::Identifier
          BaseSource.new(entry.value.to_s, entry.value.to_s)
        when Sequel::SQL::QualifiedIdentifier
          BaseSource.new(entry.table.to_s, entry.column.to_s)
        when Sequel::Dataset
          SubquerySource.new("subquery_#{object_id}", Layer.new(entry))
        else
          BaseSource.new(entry.inspect, entry.inspect)
        end
      end

      def self.infer_name(expression)
        case expression
        when Symbol then expression.to_s
        when Sequel::SQL::Identifier then expression.value.to_s
        when Sequel::SQL::QualifiedIdentifier then expression.column.to_s
        else expression.class.name
        end
      end
    end

    class BaseSource < Source
      attr_reader :relation

      def initialize(relation, alias_name)
        @relation = relation
        @alias_name = alias_name
      end

      def alias_name
        @alias_name
      end
    end

    class SubquerySource < Source
      attr_reader :layer

      def initialize(alias_name, layer)
        @alias_name = alias_name
        @layer = layer
      end
    end

    def output_name(item, index, layer)
      name = layer.output_name_for(item)
      name || "column_#{index + 1}"
    end

    def literal(dataset, expression)
      dataset.literal(expression)
    rescue StandardError
      expression.inspect
    end

    # Resolve an expression inside +layer+ into zero or more leaf provenance
    # hashes. A column reaching a UNION subquery fans out to one leaf per arm.
    def resolve_expression(layer, expression, transforms = [], context = {})
      case expression
      when nil
        [constant_leaf(nil, transforms, context)]
      when Sequel::SQL::AliasedExpression
        resolve_expression(layer, expression.expression, transforms, context)
      when Sequel::SQL::Function
        fn_transforms = transforms + [expression.name.to_s.downcase]
        expression.args.flat_map { |arg| resolve_expression(layer, arg, fn_transforms, context) }
      when Sequel::SQL::QualifiedIdentifier
        resolve_qualified(layer, expression.table, expression.column, transforms, context)
      when Sequel::SQL::Identifier
        resolve_unqualified(layer, expression.value.to_s, transforms, context)
      when Symbol
        resolve_unqualified(layer, expression.to_s, transforms, context)
      when Sequel::LiteralString
        if expression.to_s.strip == "*"
          [star_leaf(transforms, context)]
        else
          [constant_leaf(expression.to_s, transforms, context)]
        end
      when String, Numeric, TrueClass, FalseClass
        [constant_leaf(expression, transforms, context)]
      else
        [opaque_leaf(expression, transforms, context)]
      end
    end

    def resolve_qualified(layer, qualifier, column, transforms, context)
      source = layer.find_source(qualifier)
      case source
      when BaseSource
        [column_leaf(source.relation, column.to_s, transforms, context)]
      when SubquerySource
        resolve_named_column(source.layer, column.to_s, transforms, context)
      when nil
        # Qualifier not present in this layer's FROM (e.g. a column qualified
        # by the table name inside its own arm); fall back to the single source.
        if (base = layer.single_base_source)
          [column_leaf(base.relation, column.to_s, transforms, context)]
        else
          [unlocatable_leaf(qualifier.to_s, column.to_s, transforms, context)]
        end
      else
        [unlocatable_leaf(qualifier.to_s, column.to_s, transforms, context)]
      end
    end

    def resolve_unqualified(layer, column, transforms, context)
      if (base = layer.single_base_source)
        [column_leaf(base.relation, column, transforms, context)]
      elsif layer.compound?
        # Bare column inside a compound layer projection: map positionally.
        position = layer.select_items.index { |name, _expr| name == column }
        return resolve_output_position(layer, position, transforms, context) if position
        [unlocatable_leaf(nil, column, transforms, context)]
      elsif (source = layer.from_sources.first)
        case source
        when BaseSource then [column_leaf(source.relation, column, transforms, context)]
        when SubquerySource then resolve_named_column(source.layer, column, transforms, context)
        else [unlocatable_leaf(nil, column, transforms, context)]
        end
      else
        [unlocatable_leaf(nil, column, transforms, context)]
      end
    end

    # Resolve a column name of a subquery/UNION layer to the positional
    # projections of its arms.
    def resolve_named_column(layer, name, transforms, context)
      position = layer.select_items.index { |output_name, _item| output_name == name }
      return resolve_output_position(layer, position, transforms, context) if position

      # A SELECT * / unprojected from_self wrapper exposes the inner layer's
      # columns by name; pass the reference through to the sole source. This
      # handles Sequel's default union wrapping (`SELECT * FROM (UNION ...) t1`).
      explicit_select = layer.dataset.opts[:select]
      star_only = explicit_select.nil? ||
                  explicit_select.all? { |item| item.is_a?(Sequel::SQL::ColumnAll) }
      if star_only
        sub_sources = layer.from_sources.grep(SubquerySource)
        if sub_sources.length == 1
          return resolve_named_column(sub_sources.first.layer, name, transforms, context)
        end
        if (base = layer.single_base_source)
          return [column_leaf(base.relation, name, transforms, context)]
        end
      end

      [unlocatable_leaf(nil, name, transforms, context)]
    end

    # Resolve the projection at zero-based +position+ of a layer. For a
    # compound (UNION ALL) layer this fans out across every arm at the same
    # positional slot.
    def resolve_output_position(layer, position, transforms = [], context = {})
      items = layer.select_items
      return [] if position.nil? || position.negative? || position >= items.length

      if layer.compound?
        leaves = []
        layer.compound_layers.each_with_index do |arm_layer, arm_index|
          arm_item = arm_layer.select_items[position]
          next unless arm_item
          arm_context = context.merge("arm_index" => arm_index, "union_position" => position)
          leaves.concat(resolve_expression(arm_layer, arm_item.last, transforms, arm_context))
        end
        leaves
      else
        _name, item = items[position]
        resolve_expression(layer, item, transforms, context.merge("union_position" => position))
      end
    end

    def extract_filters(layer, where_expr, dataset)
      return [] if where_expr.nil?
      predicates = []
      walk_predicate(layer, where_expr, predicates, dataset)
      predicates
    end

    def walk_predicate(layer, expression, acc, dataset)
      if expression.is_a?(Sequel::SQL::BooleanExpression)
        op = expression.op
        if op.to_s.upcase == "AND"
          expression.args.each { |arg| walk_predicate(layer, arg, acc, dataset) }
        elsif op.to_s == "="
          left, right = expression.args
          column_expr, value_expr = if column_reference?(left)
                                      [left, right]
                                    elsif column_reference?(right)
                                      [right, left]
                                    else
                                      [left, right]
                                    end
          acc << {
            "path" => ref_path(column_expr),
            "parameter" => primitive_value(value_expr),
            "value_sql" => literal(dataset, value_expr),
            "sources" => resolve_expression(layer, column_expr)
          }
        else
          acc << { "path" => ref_path(expression), "parameter" => nil,
                   "value_sql" => literal(dataset, expression),
                   "sources" => resolve_expression(layer, expression) }
        end
      else
        acc << { "path" => expression.inspect, "parameter" => nil,
                 "value_sql" => literal(dataset, expression), "sources" => [] }
      end
    end

    def column_reference?(expression)
      expression.is_a?(Sequel::SQL::QualifiedIdentifier) ||
        expression.is_a?(Sequel::SQL::Identifier) ||
        expression.is_a?(Symbol)
    end

    def ref_path(expression)
      case expression
      when Sequel::SQL::QualifiedIdentifier then "#{expression.table}.#{expression.column}"
      when Sequel::SQL::Identifier then expression.value.to_s
      when Symbol then expression.to_s
      else expression.inspect
      end
    end

    def primitive_value(expression)
      case expression
      when String, Numeric, TrueClass, FalseClass, NilClass then expression
      when Sequel::SQL::AliasedExpression then primitive_value(expression.expression)
      else nil
      end
    end

    # Build a leaf for a concrete table/view column and enrich it with the
    # catalog evidence the dictionary actually holds.
    def column_leaf(relation, column, transforms, context)
      kind = @catalog&.kind_of(relation)
      kind ||= :unknown
      public_columns = @catalog&.columns_of(relation)
      located = public_columns.nil? || public_columns.include?(column)
      definition_available =
        if @catalog.respond_to?(:definition_available?)
          @catalog.definition_available?(relation)
        else
          kind != "view"
        end

      leaf = {
        "kind" => "column",
        "relation" => relation,
        "relation_kind" => kind.to_s,
        "column" => column,
        "transforms" => transforms,
        "arm_index" => context["arm_index"],
        "union_position" => context["union_position"],
        "located_in_catalog" => located,
        "resolution" => nil,
        "evidence" => [],
        "gap" => nil
      }

      case kind.to_s
      when "table"
        leaf["resolution"] = "exact_base_column"
        type = @catalog&.column_type(relation, column)
        leaf["evidence"] << "PRAGMA table_info(#{relation}) 定位原表列 #{column}#{type ? " (#{type})" : ""}"
      when "view"
        leaf["evidence"] << "PRAGMA table_info(#{relation}) 仅能定位部署视图的公开列 #{column}；公开投影列=#{Array(public_columns).join(", ")}"
        if definition_available
          leaf["resolution"] = "view_public_column_with_definition"
        else
          leaf["resolution"] = "view_public_column_unresolved"
          leaf["gap"] =
            "部署视图 #{relation} 只有公开投影（#{Array(public_columns).join(", ")}）进入数据字典证据，" \
            "缺少视图定义（CREATE VIEW 体及其到基表/基列的映射），因此列 #{column} 的来源只能报告到视图公开列；" \
            "要继续追溯必须补采该视图的定义 SQL 或部署目录中的列血缘。"
        end
      else
        leaf["resolution"] = "unknown_relation"
        leaf["gap"] = "目录中找不到关系 #{relation}，无法定位列 #{column} 的来源"
      end

      unless located
        leaf["located_in_catalog"] = false
        leaf["gap"] = [leaf["gap"], "目录公开列中不包含 #{column}"].compact.join("；")
      end

      leaf
    end

    def constant_leaf(value, transforms, context)
      { "kind" => "constant", "relation" => nil, "relation_kind" => nil,
        "column" => nil, "value" => value, "transforms" => transforms,
        "arm_index" => context["arm_index"], "union_position" => context["union_position"],
        "located_in_catalog" => true, "resolution" => "constant", "evidence" => [], "gap" => nil }
    end

    def star_leaf(transforms, context)
      { "kind" => "aggregate_star", "relation" => nil, "relation_kind" => nil,
        "column" => "*", "transforms" => transforms,
        "arm_index" => context["arm_index"], "union_position" => context["union_position"],
        "located_in_catalog" => true, "resolution" => "aggregate", "evidence" => [], "gap" => nil }
    end

    def unlocatable_leaf(relation, column, transforms, context)
      { "kind" => "column", "relation" => relation, "relation_kind" => "unknown",
        "column" => column, "transforms" => transforms,
        "arm_index" => context["arm_index"], "union_position" => context["union_position"],
        "located_in_catalog" => false, "resolution" => "unresolved",
        "evidence" => [], "gap" => "无法在查询结构/目录中定位 #{relation ? "#{relation}." : ""}#{column}" }
    end

    def opaque_leaf(expression, transforms, context)
      { "kind" => "opaque_expression", "relation" => nil, "relation_kind" => nil,
        "column" => expression.class.name, "transforms" => transforms,
        "arm_index" => context["arm_index"], "union_position" => context["union_position"],
        "located_in_catalog" => false, "resolution" => "opaque",
        "evidence" => [], "gap" => "暂不支持的表达式节点: #{expression.inspect[0, 200]}" }
    end
  end
end
