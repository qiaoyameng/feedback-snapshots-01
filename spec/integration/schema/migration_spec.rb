# frozen_string_literal: true

require "dry/schema"

RSpec.describe Dry::Schema::Migration, "staged dialect migration" do
  let(:old_a) do
    Dry::Schema.Params do
      required(:sku).filled(:string)
      required(:cartons).filled(:integer)
    end
  end

  let(:old_b) do
    Dry::Schema.Params do
      required(:sku).filled(:string)
      required(:cartons).filled(:integer)
      required(:weight_kg).filled(:decimal)
    end
  end

  let(:new_b) do
    Dry::Schema.JSON do
      required(:sku).filled(:string)
      required(:weight_kg).filled(:decimal)
    end
  end

  let(:migration) do
    Dry::Schema.migrate({"A" => old_a, "B" => old_b}, default: "A").tap do |m|
      m.enable("B")
      m.register("B-json", new_b)
      m.enable("B-json")
    end
  end

  def payload(credential, cartons: "2", weight: "2.5")
    {"sku" => credential, "cartons" => cartons, "weight_kg" => weight}
  end

  def b_payload(credential, weight: "2.5")
    {"sku" => credential, "weight_kg" => weight}
  end

  it "builds and calls old and new processors interleaved in one process" do
    results = 3.times.map do
      [
        migration.call("A-1", payload("A-1"), dialect: "A").to_h,
        migration.call("B-1", payload("B-1", cartons: "3"), dialect: "B").to_h,
        migration.call("B-2", b_payload("B-2"), dialect: "B-json").to_h
      ]
    end

    expect(results.uniq).to eql(
      [[{sku: "A-1", cartons: 2},
        {sku: "B-1", cartons: 3, weight_kg: BigDecimal("2.5")},
        {sku: "B-2", weight_kg: BigDecimal("2.5")}]]
    )
  end

  it "keeps a bound dialect after the new variant is withdrawn" do
    migration.call("B-1", b_payload("B-1"), dialect: "B-json")
    migration.rollback("B-json")

    expect(migration.call("B-1", b_payload("B-1"), dialect: "B-json").to_h)
      .to eql(sku: "B-1", weight_kg: BigDecimal("2.5"))
    expect(migration.call("A-1", payload("A-1"), dialect: "A").to_h)
      .to eql(sku: "A-1", cartons: 2)
    expect(migration).to be_enabled("A")
  end

  it "recovers the dialect, raw field names, and historical receipt" do
    migration.call("B-1", b_payload("B-1"), dialect: "B-json")

    receipt = migration.receipt("B-1")

    expect(receipt.dialect).to eql("B-json")
    expect(receipt.processor).to eql("B-json")
    expect(receipt.fields).to eql(%w[sku weight_kg])
    expect(receipt.raw).to eql(b_payload("B-1"))
    expect(receipt.output).to eql(sku: "B-1", weight_kg: BigDecimal("2.5"))
    expect(receipt.error?("weight_kg")).to be(false)
  end

  it "answers the same receipt after the new variant is withdrawn" do
    migration.call("B-1", b_payload("B-1"), dialect: "B-json")
    before = migration.receipt("B-1")

    migration.rollback("B-json")

    expect(migration.receipt("B-1")).to eql(before)
    expect(migration.call("B-1", b_payload("B-1"), dialect: "B-json").to_h).to eql(before.output)
  end

  it "replays unfinished work once and keeps completed work idempotent" do
    migration.accept("B-2", dialect: "B-json")
    migration.accept("A-2", dialect: "A")

    expect(migration.unfinished).to eql(%w[A-2 B-2])

    interrupted = migration.interrupt
    expect(interrupted).to eql(%w[A-2 B-2])
    expect { migration.call("A-3", payload("A-3"), dialect: "A") }
      .to raise_error(ArgumentError, /suspended/)

    migration.resume
    migration.rollback("B-json")

    expect(migration.replay("B-2", b_payload("B-2")).to_h)
      .to eql(sku: "B-2", weight_kg: BigDecimal("2.5"))
    expect(migration.replay("A-2", payload("A-2")).to_h)
      .to eql(sku: "A-2", cartons: 2)
    expect(migration.unfinished).to eql([])

    expect(migration.replay("B-2", b_payload("B-2")).to_h)
      .to eql(sku: "B-2", weight_kg: BigDecimal("2.5"))
  end

  it "restarts in-flight and arriving credentials each with their own dialect" do
    migration.accept("B-9", dialect: "B-json")
    migration.call("A-1", payload("A-1"), dialect: "A")

    snapshot = migration.snapshot
    restarted = Dry::Schema.migrate(
      {"A" => old_a, "B" => old_b, "B-json" => new_b},
      default: "A",
      snapshot: snapshot
    )

    expect(restarted.unfinished).to eql(["B-9"])

    restarted.rollback("B-json")

    expect(restarted.replay("B-9", b_payload("B-9")).to_h)
      .to eql(sku: "B-9", weight_kg: BigDecimal("2.5"))
    expect(restarted.call("B-10", payload("B-10", cartons: "2"), dialect: "B").to_h)
      .to eql(sku: "B-10", cartons: 2, weight_kg: BigDecimal("2.5"))
    expect(restarted.unfinished).to eql([])
  end

  it "isolates the old variants while the new variant is switched off" do
    warm = migration.call("A-1", payload("A-1"), dialect: "A").to_h
    migration.rollback("B-json")

    expect(migration.call("A-1", payload("A-1")).to_h).to eql(warm)
    expect(migration.dialect_for("A-1")).to eql("A")
    expect(migration.enabled?("A")).to be(true)
  end

  it "looks up historical errors through receipt-style paths" do
    migration.call("B-1", b_payload("B-1", weight: "bad"), dialect: "B-json")

    receipt = migration.receipt("B-1")

    expect(receipt).to be_a(Dry::Schema::Migration::Receipt)
    expect(receipt.errors).to eql(weight_kg: ["must be a decimal"])
    expect(receipt.error?("weight_kg")).to be(true)
    expect(receipt.error?([:weight_kg])).to be(true)
    expect(receipt.error?("sku")).to be(false)
  end

  it "matches a cold-start old program on old outputs" do
    old_input = payload("A-1", cartons: "x")
    warm = migration.call("A-1", old_input, dialect: "A")

    cold_schema = Dry::Schema.Params do
      required(:sku).filled(:string)
      required(:cartons).filled(:integer)
    end

    cold = cold_schema.call(old_input)

    expect(warm.to_h).to eql(cold.to_h)
    expect(warm.errors.to_h).to eql(cold.errors.to_h)
    expect(warm.message_set.map { |m| [m.path, m.predicate] })
      .to eql(cold.message_set.map { |m| [m.path, m.predicate] })
  end
end
