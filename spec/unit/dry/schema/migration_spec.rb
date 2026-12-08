# frozen_string_literal: true

require "dry/schema"

RSpec.describe Dry::Schema::Migration do
  let(:old_a) do
    Dry::Schema.Params do
      required(:sku).filled(:string)
      required(:cartons).filled(:integer)
    end
  end

  let(:new_b) do
    Dry::Schema.JSON do
      required(:sku).filled(:string)
      required(:weight_kg).filled(:decimal)
    end
  end

  let(:migration) do
    Dry::Schema.migrate({"A" => old_a}, default: "A").tap do |m|
      m.register("B-json", new_b)
      m.enable("B-json")
    end
  end

  it "binds a dialect to the first credential and keeps it after rollback" do
    migration.call("B-1", {"sku" => "B-1", "weight_kg" => "2.5"}, dialect: "B-json")
    migration.rollback("B-json")

    expect(migration.dialect_for("B-1")).to eql("B-json")

    result = migration.call("B-1", {"sku" => "B-1", "weight_kg" => "2.5"})

    expect(result.to_h).to eql(sku: "B-1", weight_kg: BigDecimal("2.5"))
  end

  it "rejects a different payload for an accepted credential" do
    migration.call("B-1", {"sku" => "B-1", "weight_kg" => "2.5"}, dialect: "B-json")

    expect { migration.call("B-1", {"sku" => "B-1", "weight_kg" => "3.5"}, dialect: "B-json") }
      .to raise_error(ArgumentError, /different payload/)
  end

  it "rejects new work while interrupted but still replays unfinished work" do
    migration.accept("B-2", dialect: "B-json")
    migration.interrupt

    expect { migration.call("A-2", {"sku" => "A-2", "cartons" => "2"}, dialect: "A") }
      .to raise_error(ArgumentError, /suspended/)

    expect(migration.replay("B-2", {"sku" => "B-2", "weight_kg" => "2.5"}).to_h)
      .to eql(sku: "B-2", weight_kg: BigDecimal("2.5"))
  end

  it "serializes state without exposing a live result object" do
    migration.call("B-1", {"sku" => "B-1", "weight_kg" => "2.5"}, dialect: "B-json")

    snapshot = migration.snapshot
    expect(snapshot.fetch(:receipts)).to include("B-1")
    expect(snapshot.fetch(:receipts).fetch("B-1")).to include(:raw, :output, :errors)
    expect(snapshot.fetch(:bindings)).to be_empty
    expect(snapshot.fetch(:enabled)).to include("A")
  end
end
