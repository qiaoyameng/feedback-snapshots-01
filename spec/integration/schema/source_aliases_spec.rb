# frozen_string_literal: true

RSpec.describe "Source aliases" do
  def aliased_params(&)
    Dry::Schema.Params do
      config.source_aliases = true
      instance_exec(&)
    end
  end

  def aliased_schema(&)
    Dry::Schema.define do
      config.source_aliases = true
      instance_exec(&)
    end
  end

  def aliased_json(&)
    Dry::Schema.JSON do
      config.source_aliases = true
      instance_exec(&)
    end
  end

  shared_examples "source compatible entry points" do
    it "reads the canonical key when both names are present" do
      expect(schema.(canonical_input).to_h).to eql(canonical_output)
    end

    it "reads the source key when the canonical key is absent" do
      expect(schema.(source_input).to_h).to eql(source_output)
    end

    it "never treats an explicit invalid canonical value as absent" do
      expect(schema.(invalid_canonical_input).errors.to_h).to eql(invalid_canonical_errors)
    end

    it "reports the source key and its position in error receipts" do
      result = schema.(invalid_source_input)

      expect(result.errors.to_h).to eql(source_error_hash)
      expect(result.errors.map(&:path)).to eql(source_error_paths)
    end
  end

  describe "top-level keys" do
    let(:schema) do
      aliased_params do
        required(:site).filled(:string, source: :depot)
      end
    end

    let(:canonical_input) { {site: "ok", depot: "x"} }
    let(:canonical_output) { {site: "ok"} }
    let(:source_input) { {depot: "x"} }
    let(:source_output) { {site: "x"} }
    let(:invalid_canonical_input) { {site: "", depot: "x"} }
    let(:invalid_canonical_errors) { {site: ["must be filled"]} }
    let(:invalid_source_input) { {depot: ""} }
    let(:source_error_hash) { {depot: ["must be filled"]} }
    let(:source_error_paths) { [[:depot]] }

    include_examples "source compatible entry points"

    it "keeps string and symbol forms of the source key" do
      expect(schema.({"depot" => "x"}).to_h).to eql(site: "x")
    end

    it "works for JSON input" do
      json = aliased_json do
        required(:site).filled(:string, source: :depot)
      end

      expect(json.(site: "ok", depot: "x").to_h).to eql(site: "ok")
      expect(json.(depot: "x").to_h).to eql(site: "x")
      expect(json.(site: "", depot: "x").errors.to_h).to eql(site: ["must be filled"])
    end

    it "works without coercible keys in the root schema type" do
      strict = aliased_schema do
        required(:site).filled(:string, source: :depot)
      end

      expect(strict.(site: "ok", depot: "x").to_h).to eql(site: "ok")
      expect(strict.(depot: "x").to_h).to eql(site: "x")
      expect(strict.(site: "", depot: "x").errors.to_h).to eql(site: ["must be filled"])
    end
  end

  describe "array members" do
    let(:schema) do
      aliased_params do
        required(:items).array(:hash) do
          required(:site).filled(:string, source: :depot)
        end
      end
    end

    let(:canonical_input) { {items: [{site: "ok", depot: "x"}, {site: "ok2"}]} }
    let(:canonical_output) { {items: [{site: "ok"}, {site: "ok2"}]} }
    let(:source_input) { {items: [{depot: "x"}, {"depot" => "y"}]} }
    let(:source_output) { {items: [{site: "x"}, {site: "y"}]} }
    let(:invalid_canonical_input) { {items: [{site: "", depot: "x"}]} }
    let(:invalid_canonical_errors) { {items: {0 => {site: ["must be filled"]}}} }
    let(:invalid_source_input) { {items: [{depot: ""}, {depot: "ok"}]} }
    let(:source_error_hash) { {items: {0 => {depot: ["must be filled"]}}} }
    let(:source_error_paths) { [[:items, 0, :depot]] }

    include_examples "source compatible entry points"

    it "keeps the canonical key inside array members with mixed types" do
      expect(schema.(items: [{"site" => "ok", depot: "x"}]).to_h).to eql(items: [{site: "ok"}])
    end
  end

  describe "nested arrays" do
    let(:schema) do
      aliased_params do
        required(:items).array(:hash) do
          required(:site).filled(:string, source: :depot)
          required(:rows).array(:hash) do
            required(:site).filled(:string, source: :depot)
          end
        end
      end
    end

    let(:canonical_input) do
      {items: [{site: "ok", rows: [{site: "r", depot: "d"}]}]}
    end
    let(:canonical_output) { {items: [{site: "ok", rows: [{site: "r"}]}]} }
    let(:source_input) { {items: [{depot: "x", rows: [{depot: "d"}]}]} }
    let(:source_output) { {items: [{site: "x", rows: [{site: "d"}]}]} }
    let(:invalid_canonical_input) do
      {items: [{site: "", depot: "x", rows: [{site: "r", depot: "d"}]}]}
    end
    let(:invalid_canonical_errors) do
      {items: {0 => {site: ["must be filled"]}}}
    end
    let(:invalid_source_input) do
      {items: [{depot: "x", rows: [{depot: ""}]}]}
    end
    let(:source_error_hash) do
      {items: {0 => {rows: {0 => {depot: ["must be filled"]}}}}}
    end
    let(:source_error_paths) { [[:items, 0, :rows, 0, :depot]] }

    include_examples "source compatible entry points"

    it "does not let a nested source alias mask sibling canonical values" do
      input = {items: [{depot: "x", rows: [{site: "row", depot: "leak"}]}]}

      expect(schema.(input).to_h).to eql(
        items: [{site: "x", rows: [{site: "row"}]}]
      )
    end

    it "does not let a nested canonical key mask a sibling invalid value" do
      input = {items: [{site: "", depot: "ok", rows: [{depot: "row"}]}]}
      result = schema.(input)

      expect(result.errors.to_h)
        .to eql(items: {0 => {site: ["must be filled"]}})
    end
  end

  describe "source conditions" do
    let(:schema) do
      aliased_params do
        required(:items).array(:hash) do
          required(:branch).filled(:string)
          required(:site).filled(:string, source: {depot: {if: {key: :branch, eql: "main"}}})
        end
      end
    end

    it "reads the alias only when the per-item condition holds" do
      input = {items: [{branch: "main", depot: "x"}, {branch: "feature", depot: "x"}]}

      expect(schema.(input).to_h)
        .to eql(items: [{branch: "main", site: "x"}, {branch: "feature"}])
    end

    it "isolates source conditions between concurrent calls" do
      main = {items: Array.new(50) { {branch: "main", depot: "x"} }}
      feature = {items: Array.new(50) { {branch: "feature", depot: "x"} }}

      threads = 4.times.map { |index|
        Thread.new do
          100.times do
            if index.even?
              result = schema.(main)
              expect(result.to_h[:items].all? { |item| item[:site] == "x" }).to be(true)
            else
              result = schema.(feature)
              expect(result.to_h[:items].any? { |item| item.key?(:site) }).to be(false)
            end
          end
        end
      }

      threads.each(&:join)
    end

    it "supports a dynamic per-call source resolver" do
      resolver_schema = aliased_params do
        required(:items).array(:hash) do
          required(:site).filled(
            :string,
            source: ->(source, root, path) { path.last == 0 ? :depot : :legacy }
          )
        end
      end

      input = {items: [{depot: "a"}, {legacy: "b"}]}
      expect(resolver_schema.(input).to_h).to eql(items: [{site: "a"}, {site: "b"}])

      legacy = resolver_schema.(items: [{legacy: "a"}])
      expect(legacy.errors.to_h).to eql(items: {0 => {site: ["is missing"]}})
    end
  end

  describe "explicit override authorization" do
    it "keeps the canonical value by default" do
      schema = aliased_params do
        required(:site).filled(:string, source: :depot)
      end

      expect(schema.(site: "canonical", depot: "source").to_h).to eql(site: "canonical")
    end

    it "replaces equal values only when authorized" do
      schema = aliased_params do
        required(:site).filled(:string, source: {depot: {override: :equal}})
      end

      expect(schema.(site: "same", depot: "same").to_h).to eql(site: "same")
      expect(schema.(site: "canonical", depot: "source").to_h).to eql(site: "canonical")
    end

    it "replaces an empty canonical value only when authorized" do
      schema = aliased_params do
        required(:site).filled(:string, source: {depot: {override: :empty}})
      end

      expect(schema.(site: "", depot: "source").to_h).to eql(site: "source")
      expect(schema.(site: nil, depot: "source").to_h).to eql(site: "source")
      expect(schema.(site: "canonical", depot: "source").to_h).to eql(site: "canonical")
    end

    it "replaces conflicting values only when authorized" do
      schema = aliased_params do
        required(:site).filled(:string, source: {depot: {override: :always}})
      end

      expect(schema.(site: "canonical", depot: "source").to_h).to eql(site: "source")
    end

    it "keeps override authorization inside nested array members" do
      schema = aliased_params do
        required(:items).array(:hash) do
          required(:site).filled(:string, source: {depot: {override: :equal}})
        end
      end

      input = {items: [{site: "same", depot: "same"}, {site: "canonical", depot: "source"}]}
      expect(schema.(input).to_h)
        .to eql(items: [{site: "same"}, {site: "canonical"}])
    end
  end

  describe "authorized extra fields" do
    let(:schema) do
      aliased_params do
        config.validate_keys = true

        required(:items).array(:hash) do
          required(:site).filled(:string, source: :depot, extra: :legacy)
        end
      end
    end

    it "preserves authorized extras in nested items" do
      input = {items: [{depot: "x", legacy: "kept"}]}

      expect(schema.(input).to_h).to eql(items: [{site: "x", legacy: "kept"}])
      expect(schema.(input).errors.to_h).to eql({})
    end

    it "still rejects unauthorized extras" do
      input = {items: [{depot: "x", legacy: "kept", other: 1}]}

      expect(schema.(input).errors.to_h).to eql(items: {0 => {other: ["is not allowed"]}})
    end
  end

  describe "disabled compatibility" do
    it "ignores source declarations and keeps the original error path" do
      schema = Dry::Schema.Params do
        required(:site).filled(:string, source: :depot)
      end

      expect(schema.(depot: "x").to_h).to eql({})
      expect(schema.(depot: "x").errors.to_h).to eql(site: ["is missing"])
      expect(schema.(site: "", depot: "x").errors.to_h).to eql(site: ["must be filled"])
    end

    it "ignores extra declarations and still rejects the extra field" do
      schema = Dry::Schema.Params do
        config.validate_keys = true

        required(:site).filled(:string, extra: :legacy)
      end

      expect(schema.(site: "ok", legacy: "kept").to_h).to eql(site: "ok")
      expect(schema.(site: "ok", legacy: "kept").errors.to_h)
        .to eql(legacy: ["is not allowed"])
    end
  end

  describe "inherited definitions" do
    it "applies aliases declared in a parent to a child schema" do
      parent = aliased_params do
        required(:site).filled(:string, source: :depot)
      end

      child = Dry::Schema.Params(parent: parent) do
        required(:rows).array(:hash) do
          required(:site).filled(:string, source: :depot)
        end
      end

      expect(child.(site: "ok", rows: [{depot: "r"}]).to_h)
        .to eql(site: "ok", rows: [{site: "r"}])
    end
  end
end
