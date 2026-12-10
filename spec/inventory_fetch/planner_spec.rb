require 'spec_helper'
require 'inventory_fetch'
require 'inventory_fetch/requirement'
require 'inventory_fetch/manifest'
require 'inventory_fetch/planner'

RSpec.describe InventoryFetch::Planner do
  let(:manifest) do
    InventoryFetch::Manifest.new(
      "vendors" => {
        "a" => { "base_uri" => "http://a", "items_path" => "/items", "normalizer" => "rails" },
        "b" => { "base_uri" => "http://b", "items_path" => "/items", "normalizer" => "json" },
        "c" => { "base_uri" => "http://c", "items_path" => "/items", "normalizer" => "json" }
      },
      "conditions" => {
        "A-1" => { "vendor" => "a", "categories" => %w[widgets gadgets] },
        "C-1" => {
          "vendor" => "c",
          "pairs" => [
            { "category" => "winter", "date" => "2026-11-01" },
            { "category" => "spring", "date" => "" }
          ]
        }
      },
      "batches" => [
        {
          "id" => "two-slots",
          "budget" => 2,
          "requirement_ids" => ["A-1", "C-1:winter@2026-11-01", "C-1:spring@="],
          "units" => [
            {
              "vendor" => "a", "requirement_ids" => ["A-1"],
              "proves_requirement_ids" => ["A-1"], "reason" => "intersection"
            },
            {
              "vendor" => "c",
              "requirement_ids" => ["C-1:winter@2026-11-01", "C-1:spring@="],
              "proves_requirement_ids" => ["C-1:winter@2026-11-01", "C-1:spring@="],
              "reason" => "pair"
            }
          ]
        }
      ]
    )
  end

  it "fits the intersection and the pair into two slots" do
    plan = described_class.new(manifest).plan("two-slots")

    expect(plan.cost).to eq(2)
    expect(plan.complete?).to be(true)
    expect(plan.requests.map(&:vendor)).to contain_exactly("a", "c")
  end

  it "shows that splitting the intersection spends both slots and still leaves the pair out" do
    split = described_class.new(manifest).forced_split("two-slots")

    expect(split["cost"]).to eq(3)
    expect(split["funded"]).to eq([["A-1/widgets"], ["A-1/gadgets"]])
    expect(split["not_executed"]).to eq([["C-1:winter@2026-11-01", "C-1:spring@="]])
    expect(split["uncovered_requirement_ids"]).to include("A-1")
  end

  it "does not count a split request as proving the intersection" do
    split_unit = {
      "id" => "split-only",
      "budget" => 1,
      "requirement_ids" => ["A-1"],
      "units" => [
        {
          "vendor" => "a", "requirement_ids" => ["A-1"],
          "proves_requirement_ids" => [], "reason" => "split into single categories"
        }
      ]
    }
    with_split = InventoryFetch::Manifest.new(
      "vendors" => manifest.vendors,
      "conditions" => { "A-1" => { "vendor" => "a", "categories" => %w[widgets gadgets] } },
      "batches" => [split_unit]
    )

    plan = described_class.new(with_split).plan("split-only")

    expect(plan.requests).to be_empty
    expect(plan.missing.map(&:id)).to eq(["A-1"])
    expect(plan.rejected.first["reason"]).to include("does not prove")
  end
end
