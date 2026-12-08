# frozen_string_literal: true

require "dry/schema"

RSpec.describe Dry::Schema, "source registration identity" do
  let(:old_key) { Dry::Schema::Key.new(:old_registration, name: :quantity, coercer: :to_sym.to_proc) }
  let(:new_key) { Dry::Schema::Key.new(:new_registration, name: :quantity, coercer: :to_sym.to_proc) }

  before do
    [Dry::Schema::Key, Dry::Schema::KeyMap, Dry::Schema::KeyCoercer].each { |klass| klass.cache.clear }
  end

  it "keeps two arrivals whose display name matches but whose source registration differs" do
    key_map = Dry::Schema::KeyMap.new([old_key, new_key])

    expect(key_map.count).to be(2)
    expect(key_map.map(&:id)).to eql(%i[old_registration new_registration])
    expect(key_map.map(&:name)).to eql(%i[quantity quantity])
  end

  it "coerces each arrival from its own source key" do
    key_map = Dry::Schema::KeyMap.new([old_key, new_key])
    coercer = Dry::Schema::KeyCoercer.symbolized(key_map)

    result = coercer.call(
      "old_registration" => "2",
      "new_registration" => "3",
      "quantity" => "9"
    )

    expect(result).to eql(old_registration: "2", new_registration: "3")
  end

  it "falls back to the display name when the source key is absent" do
    key_map = Dry::Schema::KeyMap.new([old_key, new_key])
    coercer = Dry::Schema::KeyCoercer.symbolized(key_map)

    expect(coercer.call(quantity: "7")).to eql(
      old_registration: "7", new_registration: "7"
    )
  end

  it "does not manufacture a second measurement when the same registration is delivered twice" do
    key_map = Dry::Schema::KeyMap.new([old_key, old_key])
    coercer = Dry::Schema::KeyCoercer.symbolized(key_map)

    expect(key_map.count).to be(1)
    expect(coercer.call("old_registration" => "4")).to eql(old_registration: "4")
  end

  it "does not let two distinct registrations share a key-map cache entry" do
    old_map = Dry::Schema::KeyMap.new([old_key])
    new_map = Dry::Schema::KeyMap.new([new_key])

    expect(old_map).not_to be(new_map)
    expect(old_map.map(&:id)).to eql([:old_registration])
    expect(new_map.map(&:id)).to eql([:new_registration])
  end

  it "rebuilds the same accounting after a restart clears the caches" do
    source = {"old_registration" => "2", "new_registration" => "3", "quantity" => "9"}
    before_restart = Dry::Schema::KeyCoercer.symbolized(
      Dry::Schema::KeyMap.new([old_key, new_key])
    ).call(source)

    [Dry::Schema::Key, Dry::Schema::KeyMap, Dry::Schema::KeyCoercer].each { |klass| klass.cache.clear }

    after_restart = Dry::Schema::KeyCoercer.symbolized(
      Dry::Schema::KeyMap.new([old_key, new_key])
    ).call(source)

    expect(after_restart).to eql(before_restart)
  end

  it "does not collapse registrations that collide only by hash value" do
    colliding_id = Class.new do
      attr_reader :value

      def initialize(value)
        @value = value
      end

      def hash
        7
      end

      def eql?(other)
        other.is_a?(self.class) && value == other.value
      end
      alias_method :==, :eql?
    end

    old_source = colliding_id.new(:old)
    new_source = colliding_id.new(:new)

    old_entry = Dry::Schema::Key.new(old_source, name: :quantity)
    new_entry = Dry::Schema::Key.new(new_source, name: :quantity)

    expect(old_entry).not_to eql(new_entry)
    expect(Dry::Schema::KeyMap.new([old_entry, new_entry]).count).to be(2)
    expect(Dry::Schema::KeyMap.new([old_entry])).not_to be(Dry::Schema::KeyMap.new([new_entry]))
  end

  it "keeps normal key output unchanged" do
    schema = Dry::Schema.Params { required(:quantity).filled(:integer) }
    result = schema.("quantity" => "5")

    expect(result).to be_success
    expect(result.to_h).to eql(quantity: 5)
  end
end
