# frozen_string_literal: true

require "dry/schema"

RSpec.describe Dry::Schema::Migration, "load isolation", timeout: 120 do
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

  def a_input(index)
    {"sku" => "A-#{index}", "cartons" => (index % 5).to_s}
  end

  def b_input(index)
    {"sku" => "B-#{index}", "cartons" => (index % 5).to_s, "weight_kg" => "2.5"}
  end

  def new_input(index)
    {"sku" => "N-#{index}", "weight_kg" => "2.5"}
  end

  def percentile(durations, fraction)
    sorted = durations.sort
    sorted[(sorted.length * fraction).ceil - 1]
  end

  def elapsed_for(total, &block)
    started = Process.clock_gettime(Process::CLOCK_MONOTONIC)
    total.times(&block)
    Process.clock_gettime(Process::CLOCK_MONOTONIC) - started
  end

  it "keeps A serving while B is switched off under continuous load" do
    total = 10_000
    migration = Dry::Schema.migrate({"A" => old_a, "B" => old_b}, default: "A")
    migration.enable("B")
    migration.register("B-json", new_b)
    migration.enable("B-json")

    2_000.times do |index|
      migration.call("warm-#{index}", a_input(index), dialect: "A")
    end

    a_latencies = []
    b_latencies = []
    failures = []

    total.times do |index|
      started = Process.clock_gettime(Process::CLOCK_MONOTONIC)

      case index % 10
      when 0, 1, 2, 3, 4, 5
        result = migration.call("A-#{index}", a_input(index), dialect: "A")
        a_latencies << Process.clock_gettime(Process::CLOCK_MONOTONIC) - started
        failures << [index, :a, result.errors.to_h] unless result.success?
      when 6, 7
        result = migration.call("B-#{index}", b_input(index), dialect: "B")
        b_latencies << Process.clock_gettime(Process::CLOCK_MONOTONIC) - started
        failures << [index, :b, result.errors.to_h] unless result.success?
      else
        dialect = index < 7_000 ? "B-json" : "B"
        payload = dialect.eql?("B-json") ? new_input(index) : b_input(index)
        result = migration.call("N-#{index}", payload, dialect: dialect)
        b_latencies << Process.clock_gettime(Process::CLOCK_MONOTONIC) - started
        failures << [index, :new, result.errors.to_h] unless result.success?
      end

      migration.rollback("B-json") if index == 7_000
    end

    expect(failures).to eql([])

    baseline = Class.new(Dry::Schema::Params) do
      define do
        required(:sku).filled(:string)
        required(:cartons).filled(:integer)
      end
    end.new

    2_000.times { |index| baseline.call(a_input(index)) }

    # Measure p95 on the same iteration, alternating the two implementations so
    # GC and thermal noise affect both sides evenly. The median of several
    # rounds rejects single-run outliers while still enforcing the 2x bound.
    pairs = 5.times.map do
      GC.start

      direct_latencies = []
      migration_latencies = []

      total.times do |index|
        direct_started = Process.clock_gettime(Process::CLOCK_MONOTONIC)
        baseline.call(a_input(index))
        direct_latencies << Process.clock_gettime(Process::CLOCK_MONOTONIC) - direct_started

        migration_started = Process.clock_gettime(Process::CLOCK_MONOTONIC)
        migration.call("p95-#{index}-#{rand(1_000_000)}", a_input(index), dialect: "A")
        migration_latencies << Process.clock_gettime(Process::CLOCK_MONOTONIC) - migration_started
      end

      [
        percentile(migration_latencies, 0.95),
        percentile(direct_latencies, 0.95)
      ]
    end

    expect(pairs.length).to be(5)
    expect(percentile(pairs.map(&:first), 0.5))
      .to be <= 2 * percentile(pairs.map(&:last), 0.5)
    expect(a_latencies.length).to be >= 6_000
    expect(migration.dialect_for("A-0")).to eql("A")
    expect(migration).to be_enabled("A")
    expect(migration).not_to be_enabled("B-json")
  end

  it "produces old A output identical to a cold-start old program" do
    migration = Dry::Schema.migrate({"A" => old_a, "B" => old_b}, default: "A")
    migration.enable("B")
    migration.register("B-json", new_b)
    migration.enable("B-json")

    inputs = 200.times.map { |index| a_input(index) }
    warm = inputs.map { |input| migration.call("A-#{input["sku"]}", input, dialect: "A") }

    migration.rollback("B-json")

    cold = inputs.map { |input| old_a.call(input) }

    warm.zip(cold).each do |warm_result, cold_result|
      expect(warm_result.to_h).to eql(cold_result.to_h)
      expect(warm_result.errors.to_h).to eql(cold_result.errors.to_h)
      expect(warm_result.message_set.map { |m| [m.path, m.predicate, m.args] })
        .to eql(cold_result.message_set.map { |m| [m.path, m.predicate, m.args] })
    end
  end
end
