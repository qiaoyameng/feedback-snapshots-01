# frozen_string_literal: true

require "dry/schema/path"

RSpec.describe Dry::Schema::Path, "receipt notation" do
  describe ".call" do
    it "parses bracket and dot index notation into integer segments" do
      expect(Dry::Schema::Path["box[0].weight_kg"].keys).to eql([:box, 0, :weight_kg])
      expect(Dry::Schema::Path["box.0.weight_kg"].keys).to eql([:box, 0, :weight_kg])
    end

    it "keeps literal field names intact" do
      expect(Dry::Schema::Path["box.weight_kg"].keys).to eql([:box, :weight_kg])
    end
  end

  describe "#include?" do
    it "matches string and symbol segments with the same name" do
      expect(Dry::Schema::Path["box"].include?(Dry::Schema::Path[:box])).to be(true)
      expect(Dry::Schema::Path[%i[box weight]].include?("box")).to be(true)
    end

    it "matches integer indexes and their string form" do
      expect(Dry::Schema::Path[[:box, 0, :weight]].include?([:box, "0"])).to be(true)
      expect(Dry::Schema::Path[[:box, "0"]].include?([:box, 0])).to be(true)
    end

    it "does not match a longer path into a shorter one" do
      expect(Dry::Schema::Path[%i[a b c]].include?(Dry::Schema::Path[%i[a b c d]]))
        .to be(false)
    end
  end

  describe "#<=>" do
    it "compares mixed index and key segments without raising" do
      expect { Dry::Schema::Path[[:box, 0, :weight]] <=> Dry::Schema::Path[[:box, 1]] }
        .not_to raise_error
      expect { Dry::Schema::Path[%i[box weight]] <=> Dry::Schema::Path[[:box, 1]] }
        .not_to raise_error
    end

    it "sorts mixed paths deterministically" do
      paths = [
        Dry::Schema::Path[[:box, 1]],
        Dry::Schema::Path[%i[box weight]],
        Dry::Schema::Path[[:box, 0, :weight]]
      ]

      expect(paths.sort.map(&:keys)).to eql(
        [[:box, 0, :weight], [:box, 1], [:box, :weight]]
      )
    end
  end
end
