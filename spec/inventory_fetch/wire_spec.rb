require 'spec_helper'
require 'inventory_fetch'

RSpec.describe InventoryFetch::Wire do
  describe ".parse" do
    it "keeps an unsent key distinct from an empty value" do
      absent = described_class.parse("category=winter")
      empty = described_class.parse("category=winter&date=")

      expect(described_class.presence_for(absent, "date")).to eq(:absent)
      expect(described_class.presence_for(empty, "date")).to eq(:empty)
    end

    it "keeps a bare key distinct from an empty value" do
      bare = described_class.parse("date")
      empty = described_class.parse("date=")

      expect(bare.first.state).to eq(:bare)
      expect(empty.first.state).to eq(:empty)
    end

    it "splits a comma array into positional elements" do
      params = described_class.parse("category=a,b&date=x,", style: :csv)

      expect(described_class.values_for(params, "category")).to eq(%w[a b])
      expect(described_class.values_for(params, "date")).to eq(["x", ""])
    end

    it "keeps repeated parameters positional" do
      params = described_class.parse("date=x&date=")

      expect(params.map { |param| [param.value, param.state, param.index] })
        .to eq([["x", :present, 0], ["", :empty, 1]])
    end
  end

  describe ".encode" do
    it "writes a nil value as a bare key" do
      expect(described_class.encode([["flag", nil], ["a", "b"]])).to eq("flag&a=b")
    end
  end
end
