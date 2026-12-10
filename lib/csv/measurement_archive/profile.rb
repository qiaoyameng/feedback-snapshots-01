# frozen_string_literal: true

require "digest"
require "json"

class CSV
  class MeasurementArchive
    # One station's declared reading lexicon.
    #
    # A profile is frozen into each receipt, so changing a profile later does
    # not move already archived values or provenance.
    class Profile
      FACTORS = {
        "t" => 1_000_000,
        "kg" => 1_000,
        "g" => 1,
        "mg" => Rational(1, 1000),
      }.freeze

      attr_reader :id, :name, :decimal_mark, :places, :unit_places,
                  :unit_factors, :columns, :remark_column, :item_column,
                  :version, :digest, :write_places, :output_unit

      def self.load(source)
        data =
          case source
          when Profile
            return source
          when Hash
            source
          when String
            if File.file?(source)
              JSON.parse(File.read(source, mode: "r:bom|utf-8"))
            else
              JSON.parse(source)
            end
          else
            raise ProfileError, "profile must be a mapping, a JSON object, or a path"
          end
        new(data)
      rescue JSON::ParserError => error
        raise ProfileError, "invalid profile JSON: #{error.message}"
      end

      def initialize(data)
        unless data.is_a?(Hash)
          raise ProfileError, "profile must be a mapping"
        end
        @data = data

        @id = required_string(data, "id")
        @name = (data["name"] || @id).to_s
        @decimal_mark = data.fetch("decimal_mark", ".")
        unless [".", ","].include?(@decimal_mark)
          raise ProfileError, "decimal_mark must be \".\" or \",\""
        end

        @places = optional_places(data, "places")
        @version = data["measurement_version"]
        unless @version.is_a?(String) && !@version.empty?
          raise ProfileError, "measurement_version must be a non-empty string"
        end
        @approved = data.fetch("approved", true)
        unless [true, false].include?(@approved)
          raise ProfileError, "approved must be true or false"
        end

        @columns = {}
        columns = data["columns"] || {}
        unless columns.is_a?(Hash) && !columns.empty?
          raise ProfileError, "columns must be a non-empty mapping of unit to column"
        end
        columns.each do |unit, column|
          unless unit.is_a?(String) && !unit.empty? &&
                 column.is_a?(String) && !column.empty?
            raise ProfileError, "columns must map unit names to column names"
          end
          if @columns.key?(column)
            raise ProfileError, "column #{column.inspect} is declared for two units"
          end
          @columns[unit] = column
        end

        @unit_places = {}
        (data["unit_places"] || {}).each do |unit, value|
          unless @columns.key?(unit)
            raise ProfileError, "unit_places has undeclared unit #{unit.inspect}"
          end
          @unit_places[unit] = places_value(value, "unit_places[#{unit.inspect}]")
        end

        @unit_factors = FACTORS.dup
        (data["unit_factors"] || {}).each do |unit, value|
          unless @columns.key?(unit)
            raise ProfileError, "unit_factors has undeclared unit #{unit.inspect}"
          end
          @unit_factors[unit] = factor_value(value, unit)
        end

        @remark_column = data["remark_column"]
        @item_column = data["item_column"]
        unless @item_column.is_a?(String) && !@item_column.empty?
          raise ProfileError, "item_column must be a non-empty string"
        end

        @write_places = {}
        (data["write_places"] || {}).each do |unit, value|
          unless @unit_factors.key?(unit)
            raise ProfileError, "write_places has undeclared unit #{unit.inspect}"
          end
          @write_places[unit] = places_value(value, "write_places[#{unit.inspect}]")
        end

        @output_unit = data["output_unit"] || @columns.keys.first
        unless @output_unit.is_a?(String) && !@output_unit.empty?
          raise ProfileError, "output_unit must be a unit name"
        end
        unless @unit_factors.key?(@output_unit)
          raise ProfileError, "output_unit #{@output_unit.inspect} has no mass factor"
        end
        unless @columns.key?(@output_unit)
          raise ProfileError,
                "output_unit #{@output_unit.inspect} needs an input column so " \
                "the station can re-open a return"
        end
        unless @write_places.key?(@output_unit) || !@places.nil?
          raise ProfileError,
                "output_unit #{@output_unit.inspect} has no declared write precision"
        end

        @digest = Digest::SHA256.hexdigest(JSON.generate(@data))
      end

      def approved?
        @approved
      end

      def base_unit
        @data["base_unit"] || "g"
      end

      def declared_scale
        @places
      end

      def column_for(unit)
        @columns[unit]
      end

      def units
        @columns.keys
      end

      def places_for(unit)
        value = @unit_places.fetch(unit, @places)
        value
      end

      def scale_for(unit)
        places_for(unit)
      end

      def write_places_for(unit)
        @write_places.fetch(unit, places_for(unit))
      end

      def mark_for(unit)
        @decimal_mark
      end

      def grams_per_display_unit(unit)
        @unit_factors.fetch(unit) do
          raise ProfileError,
                "profile #{@id.inspect} has no factor for unit #{unit.inspect}"
        end
      end

      def to_snapshot
        factor_snapshot = @unit_factors.transform_values do |factor|
          if factor.is_a?(Rational)
            [factor.numerator, factor.denominator]
          else
            factor
          end
        end
        {
          "id" => @id,
          "name" => @name,
          "decimal_mark" => @decimal_mark,
          "places" => @places,
          "unit_places" => @unit_places,
          "unit_factors" => factor_snapshot,
          "columns" => @columns,
          "remark_column" => @remark_column,
          "item_column" => @item_column,
          "measurement_version" => @version,
          "approved" => @approved,
          "base_unit" => base_unit,
          "declared_scale" => declared_scale,
          "write_places" => @write_places,
          "output_unit" => @output_unit,
          "input_units" => units,
          "digest" => @digest,
        }
      end

      def self.from_snapshot(snapshot)
        new(
          "id" => snapshot["id"],
          "name" => snapshot["name"],
          "decimal_mark" => snapshot["decimal_mark"],
          "places" => snapshot["places"],
          "unit_places" => snapshot["unit_places"],
          "unit_factors" => (snapshot["unit_factors"] || {}).transform_values do |factor|
            factor.is_a?(Array) ? Rational(factor[0], factor[1]) : factor
          end,
          "columns" => snapshot["columns"],
          "remark_column" => snapshot["remark_column"],
          "item_column" => snapshot["item_column"],
          "measurement_version" => snapshot["measurement_version"],
          "approved" => snapshot["approved"],
          "base_unit" => snapshot["base_unit"],
          "write_places" => snapshot["write_places"],
          "output_unit" => snapshot["output_unit"],
        )
      end

      private

      def required_string(data, key)
        value = data[key]
        unless value.is_a?(String) && !value.empty?
          raise ProfileError, "#{key} must be a non-empty string"
        end
        value
      end

      def optional_places(data, key)
        value = data[key]
        return nil if value.nil?
        places_value(value, key)
      end

      def places_value(value, key)
        unless value.is_a?(Integer) && value >= 0
          raise ProfileError, "#{key} must be a non-negative integer"
        end
        value
      end

      def factor_value(value, unit)
        factor =
          case value
          when Integer
            Rational(value)
          when String
            Rational(value)
          when Array
            unless value.size == 2 &&
                   value.all? { |part| part.is_a?(Integer) }
              raise ProfileError,
                    "factor for #{unit.inspect} must be [numerator, denominator]"
            end
            Rational(value[0], value[1])
          else
            raise ProfileError,
                  "factor for #{unit.inspect} must be an integer, string, or pair"
          end
        unless factor.positive?
          raise ProfileError, "factor for #{unit.inspect} must be positive"
        end
        factor
      end
    end
  end
end
