require 'spec_helper'
require 'inventory_fetch'
require 'inventory_fetch/requirement'
require 'json'
require 'digest'

RSpec.describe InventoryFetch::Coverage do
  def receipt(vendor:, path:, payload:, requirement_ids:, normalizer: "json")
    body = JSON.generate(payload)
    InventoryFetch::Receipt.new(
      key: path, vendor: vendor, condition_ids: [], requirement_ids: requirement_ids,
      requirement_signatures: [], batch: "test", query: path.split("?", 2)[1].to_s,
      normalizer: normalizer, path: path, response_code: 200,
      body_sha256: Digest::SHA256.hexdigest(body), payload: payload,
      served_groups: Array(payload["served_groups"]), started_at: nil, finished_at: nil
    )
  end

  def requirement(vendor, id, match)
    InventoryFetch::Requirement.new(
      id: id, condition_id: id.split(":").first, vendor: vendor, match: match
    )
  end

  describe "vendor c positional pairing" do
    let(:winter) do
      requirement("c", "C:winter@2026-11-01",
                  "pairs" => [{ "category" => "winter", "date" => "2026-11-01" }])
    end
    let(:spring) do
      requirement("c", "C:spring@=", "pairs" => [{ "category" => "spring", "date" => "" }])
    end
    let(:clearance) do
      requirement("c", "C:clearance@~", "pairs" => [{ "category" => "clearance", "date" => nil }])
    end

    it "covers every pair in the combined response it reports" do
      payload = {
        "items" => [
          { "sku" => "S1", "groups" => ["winter@2026-11-01", "spring@="] }
        ],
        "served_groups" => ["winter@2026-11-01", "spring@="]
      }
      combined = receipt(
        vendor: "c",
        path: "/items?category=spring,clearance,winter&date=,2026-11-01",
        payload: payload,
        requirement_ids: [winter.id, spring.id, clearance.id]
      )

      expect(described_class.new(combined).evaluate(winter).covered?).to be(true)
      expect(described_class.new(combined).evaluate(spring).covered?).to be(true)
      expect(described_class.new(combined).evaluate(clearance).covered?).to be(false)
    end

    it "does not mistake a sent empty date for an unsent date" do
      # Both queries put the two categories in the same positions; only the
      # date array differs. The empty date belongs to the first category.
      payload = { "items" => [], "served_groups" => ["winter@", "spring@2026-11-01"] }
      receipt_with_empty = receipt(
        vendor: "c",
        path: "/items?category=spring,winter&date=2026-11-01,",
        payload: payload,
        requirement_ids: [winter.id, spring.id]
      )

      expect(described_class.new(receipt_with_empty).evaluate(winter).covered?).to be(false)
      expect(described_class.new(receipt_with_empty).evaluate(spring).covered?).to be(false)
    end

    it "treats a category past the end of the dates as unsent" do
      payload = { "items" => [{ "sku" => "S2", "groups" => ["clearance@~"] }] }
      repair = receipt(
        vendor: "c",
        path: "/items?category=clearance",
        payload: payload,
        requirement_ids: [clearance.id]
      )

      expect(described_class.new(repair).evaluate(clearance).covered?).to be(true)
    end
  end

  describe "vendor a intersection" do
    let(:both) do
      requirement("a", "A-1", "categories" => %w[widgets gadgets], "operator" => "intersection")
    end

    it "is not proven by either single-category question" do
      single = receipt(
        vendor: "a",
        path: "/items?category%5B%5D=widgets",
        payload: { "items" => [{ "sku" => "W" }] },
        requirement_ids: ["A-1"], normalizer: "rails"
      )

      result = described_class.new(single).evaluate(both)
      expect(result.covered?).to be(false)
      expect(result.reasons.join).to include("does not equal")
    end
  end

  describe "vendor b union" do
    it "proves a narrower union from a wider request" do
      wide = receipt(
        vendor: "b",
        path: "/items?category=books,music",
        payload: { "items" => [{ "sku" => "B" }] },
        requirement_ids: %w[B-1 B-2]
      )
      narrow = requirement("b", "B-2", "categories" => ["books"], "operator" => "union")

      expect(described_class.new(wide).evaluate(narrow).covered?).to be(true)
    end
  end
end
