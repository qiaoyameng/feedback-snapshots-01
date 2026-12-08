# frozen_string_literal: true

require "dry/schema/params"

RSpec.describe Dry::Schema::Processor, "inherited definitions" do
  it "lets a subclass reuse the parent's definition" do
    parent = Class.new(Dry::Schema::Params) do
      define do
        required(:name).filled(:string)
      end
    end

    child = Class.new(parent)

    expect(child.new.("name" => "").errors.to_h).to eql(name: ["must be filled"])
    expect(child.new.key_map.to_dot_notation).to eql(["name"])
  end

  it "does not let a child redefine mutate the parent" do
    parent = Class.new(Dry::Schema::Params) do
      define do
        required(:qty).filled(:integer)
      end
    end

    child = Class.new(parent) do
      define do
        required(:qty).filled(:decimal)
      end
    end

    expect(child.new.("qty" => "2.5").to_h).to eql(qty: BigDecimal("2.5"))
    expect(parent.new.("qty" => "2.5").errors.to_h).to eql(qty: ["must be an integer"])
  end

  it "still raises for an abstract subclass without a definition" do
    expect { Class.new(Dry::Schema::Params).new }
      .to raise_error(ArgumentError, "Cannot create a schema without a definition")
  end
end
