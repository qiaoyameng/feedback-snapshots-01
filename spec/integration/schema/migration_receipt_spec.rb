# frozen_string_literal: true

require "dry/schema"

RSpec.describe Dry::Schema::Migration, "historical receipts" do
  let(:old_a) do
    Dry::Schema.Params do
      required(:sku).filled(:string)
      required(:cartons).filled(:integer)
    end
  end

  let(:new_b) do
    Dry::Schema.JSON do
      required(:box).array(:hash) do
        required(:weight_kg).filled(:decimal)
      end
    end
  end

  let(:migration) do
    Dry::Schema.migrate({"A" => old_a}, default: "A").tap do |m|
      m.register("B-json", new_b)
      m.enable("B-json")
    end
  end

  it "finds historical errors by bracket, dot, and array notation" do
    input = {"box" => [{"weight_kg" => "bad"}, {"weight_kg" => "2.5"}]}
    migration.call("B-1", input, dialect: "B-json")
    migration.rollback("B-json")

    receipt = migration.receipt("B-1")

    expect(receipt.errors).to eql(box: {0 => {weight_kg: ["must be a decimal"]}})
    expect(receipt.error?("box[0].weight_kg")).to be(true)
    expect(receipt.error?("box.0.weight_kg")).to be(true)
    expect(receipt.error?([:box, 0, :weight_kg])).to be(true)
    expect(receipt.error?([:box, "0", :weight_kg])).to be(true)
    expect(receipt.error?("box[1].weight_kg")).to be(false)
    expect(receipt.error?("box")).to be(true)
  end

  it "keeps the original declared field names in the receipt" do
    input = {"box" => [{"weight_kg" => "2.5"}]}
    migration.call("B-1", input, dialect: "B-json")

    receipt = migration.receipt("B-1")

    expect(receipt.fields).to eql(["box[].weight_kg"])
    expect(receipt.raw).to eql(input)
    expect(receipt.output).to eql(box: [{weight_kg: BigDecimal("2.5")}])
  end

  it "keeps the dialect used at reception after rollback and replay" do
    migration.call("B-1", {"box" => [{"weight_kg" => "2.5"}]}, dialect: "B-json")
    migration.rollback("B-json")

    replayed = migration.call("B-1", {"box" => [{"weight_kg" => "2.5"}]})

    expect(replayed.to_h).to eql(migration.receipt("B-1").output)
    expect(migration.dialect_for("B-1")).to eql("B-json")
  end

  it "does not share receipts between credentials" do
    migration.call("B-1", {"box" => [{"weight_kg" => "1.5"}]}, dialect: "B-json")
    migration.call("B-2", {"box" => [{"weight_kg" => "2.5"}]}, dialect: "B-json")

    expect(migration.receipt("B-1").output).to eql(box: [{weight_kg: BigDecimal("1.5")}])
    expect(migration.receipt("B-2").output).to eql(box: [{weight_kg: BigDecimal("2.5")}])
  end
end
