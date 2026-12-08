# frozen_string_literal: true

require "warehouse_ledger"

RSpec.describe WarehouseLedger::Cell do
  it "keeps confirmed zero, unreported and cancelled visually distinct" do
    expect(described_class.unreported.state).to eq(:unreported)
    expect(described_class.unreported.value).to be_nil

    expect(described_class.confirmed_zero.state).to eq(:confirmed_zero)
    expect(described_class.confirmed_zero.value).to eq(0)

    expect(described_class.cancelled.state).to eq(:cancelled)
    expect(described_class.cancelled.value).to be_nil
  end

  it "only counted cells carry a numeric count and parts" do
    cell = described_class.counted(2, %w[p1 p2])

    expect(cell).to be_counted
    expect(cell.value).to eq(2)
    expect(cell.parts).to eq(%w[p1 p2])
    expect(cell.to_h).to eq(state: :counted, count: 2, parts: %w[p1 p2])
  end

  it "rejects unknown states and is immutable" do
    expect { described_class.new(:nope) }.to raise_error(ArgumentError)
    expect(described_class.confirmed_zero).to be_frozen
  end

  it "defines equality on state, count and parts" do
    expect(described_class.counted(1, %w[p1])).to eq(described_class.counted(1, %w[p1]))
    expect(described_class.counted(1, %w[p1])).not_to eq(described_class.counted(1, %w[p2]))
    expect(described_class.confirmed_zero).not_to eq(described_class.unreported)
  end
end

RSpec.describe WarehouseLedger::BusinessDay do
  it "assigns post-midnight work to the previous business day before cutover" do
    cutover = 6

    expect(described_class.call(Time.utc(2026, 12, 9, 5, 59), cutover)).to eq(Date.new(2026, 12, 8))
    expect(described_class.call(Time.utc(2026, 12, 9, 6, 0), cutover)).to eq(Date.new(2026, 12, 9))
    expect(described_class.call(Time.utc(2026, 12, 9, 23, 0), cutover)).to eq(Date.new(2026, 12, 9))
  end

  it "uses midnight cutover by default" do
    expect(described_class.call(Time.utc(2026, 12, 9, 0, 1), 0)).to eq(Date.new(2026, 12, 9))
  end

  it "keys a night shift by the business day it started on" do
    start = Time.utc(2026, 12, 8, 22)
    expect(described_class.shift_day(start, 6)).to eq(Date.new(2026, 12, 8))
  end
end
