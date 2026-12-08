# frozen_string_literal: true

require "dry/schema/key"
require "dry/schema/key_map"

RSpec.describe Dry::Schema::Key do
  subject(:key) { described_class.new(:old_registration, name: :quantity) }

  describe "identity" do
    it "uses the source registration id in addition to the display name" do
      other = described_class.new(:new_registration, name: :quantity)

      expect(key).not_to eql(other)
      expect(key).not_to eq(other)
      expect(key.hash).not_to eql(other.hash)
    end

    it "coalesces repeated definitions that share a registration id" do
      expect(described_class.new(:old_registration, name: :quantity)).to be(key)
    end

    it "reads a source by its registration id before falling back to the display name" do
      other = described_class.new(:new_registration, name: :quantity)

      expect(key.read(old_registration: 2, new_registration: 3, quantity: 9) { |v| v }).to be(2)
      expect(other.read(old_registration: 2, new_registration: 3, quantity: 9) { |v| v }).to be(3)
    end

    it "still reads a source that only carries the display name" do
      expect(key.read(quantity: 7) { |v| v }).to be(7)
    end

    it "writes each registration under its own source key" do
      other = described_class.new(:new_registration, name: :quantity)
      target = {}

      key.write({old_registration: 2, new_registration: 3, quantity: 9}, target)
      other.write({old_registration: 2, new_registration: 3, quantity: 9}, target)

      expect(target).to eql(old_registration: 2, new_registration: 3)
    end

    it "keeps the legacy output key when the registration id matches the display name" do
      target = {}
      described_class.new(:quantity).write({quantity: 5}, target)

      expect(target).to eql(quantity: 5)
    end
  end

  describe "nested keys" do
    let(:members) { Dry::Schema::KeyMap.new([key]) }

    it "uses the source registration id for hash keys" do
      left = described_class::Hash.new(:old_registration, name: :shipment, members: members)
      right = described_class::Hash.new(:new_registration, name: :shipment, members: members)

      expect(left).not_to eql(right)
    end

    it "uses the source registration id for array keys" do
      left = described_class::Array.new(:old_registration, name: :items, member: members)
      right = described_class::Array.new(:new_registration, name: :items, member: members)

      expect(left).not_to eql(right)
    end
  end
end

RSpec.describe Dry::Schema::KeyMap, "identity" do
  let(:old_key) { Dry::Schema::Key.new(:old_registration, name: :quantity) }
  let(:new_key) { Dry::Schema::Key.new(:new_registration, name: :quantity) }

  it "keeps keys with the same display name but different registration ids" do
    key_map = described_class.new([old_key, new_key])

    expect(key_map.map(&:id)).to eql(%i[old_registration new_registration])
    expect(key_map.map(&:name)).to eql(%i[quantity quantity])
  end

  it "collapses duplicate deliveries of the same registration into one entry" do
    key_map = described_class.new([old_key, described_class.new([old_key]).first])

    expect(key_map.map(&:id)).to eql([:old_registration])
  end

  it "does not reuse a cached key map for a different registration id" do
    old_map = described_class.new([old_key])
    new_map = described_class.new([new_key])

    expect(old_map).not_to be(new_map)
    expect(old_map.map(&:id)).to eql([:old_registration])
    expect(new_map.map(&:id)).to eql([:new_registration])
  end

  it "preserves registration ids when keys are stringified" do
    key_map = described_class.new([old_key, new_key]).stringified

    expect(key_map.map(&:id)).to eql(%i[old_registration new_registration])
    expect(key_map.map(&:name)).to eql(%w[quantity quantity])
  end
end
