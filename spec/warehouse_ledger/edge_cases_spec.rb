# frozen_string_literal: true

require "warehouse_ledger"

RSpec.describe WarehouseLedger::Ledger, "edge cases" do
  subject(:ledger) do
    described_class.new(
      warehouse_ids: %w[wh_a wh_b],
      cutover_hours: {"wh_a" => 6, "wh_b" => 6}
    )
  end

  let(:day) { Date.new(2026, 12, 8) }

  def night_roster(warehouse)
    ledger.register_roster(
      warehouse: warehouse, shift_name: "night",
      start_time: "2026-12-08T22:00:00Z", end_time: "2026-12-09T06:00:00Z",
      status: "scheduled"
    )
  end

  it "keys same-name night shifts in two warehouses as distinct cells" do
    night_roster("wh_a")
    night_roster("wh_b")
    ledger.publish(reason: "roster")

    grid = ledger.materialized_grid
    expect(grid.keys.sort).to eq(%w[wh_a wh_b])
    expect(grid.dig("wh_a", day, "night").keys).to eq(%w[unreported])
    expect(grid.dig("wh_b", day, "night").keys).to eq(%w[unreported])
    expect(ledger.version(1).rows.map { |row| row.values_at(:warehouse, :shift) }).to contain_exactly(
      ["wh_a", "night"], ["wh_b", "night"]
    )
  end

  it "rejects intakes and transfers that target cancelled or unknown shifts" do
    ledger.register_roster(
      warehouse: "wh_a", shift_name: "off",
      start_time: "2026-12-08T22:00:00Z", end_time: "2026-12-09T02:00:00Z",
      status: "cancelled"
    )

    expect {
      ledger.record_intake(
        warehouse: "wh_a", shift_name: "off",
        occurred_at: "2026-12-09T01:00:00Z",
        zero_confirmed: true, parts: []
      )
    }.to raise_error(WarehouseLedger::ReferenceError, /cancelled/)

    expect {
      ledger.record_intake(
        warehouse: "wh_a", shift_name: "ghost",
        occurred_at: "2026-12-09T01:00:00Z",
        zero_confirmed: true, parts: []
      )
    }.to raise_error(WarehouseLedger::ReferenceError, /unknown shift/)
  end

  it "honors an explicit business day when the correction lands after midnight" do
    night_roster("wh_a")
    night_roster("wh_b")
    ledger.record_intake(
      warehouse: "wh_a", shift_name: "night",
      occurred_at: "2026-12-09T01:30:00Z",
      zero_confirmed: false, parts: %w[p1]
    )
    ledger.publish(reason: "reports")

    ledger.record_transfer(
      transfer_id: "t1", part_id: "p1",
      from_warehouse: "wh_a", to_warehouse: "wh_b", to_shift: "night",
      occurred_at: "2026-12-10T09:00:00Z", business_day: "2026-12-08"
    )
    ledger.publish(reason: "late correction")

    expect(ledger.reader.snapshot.owner_of("p1")).to eq(["wh_b", day, "night"])
    expect(ledger.materialized_grid).to eq(ledger.independent_recompute)
  end

  it "accepts string business days through the reader and version lookup" do
    night_roster("wh_a")
    ledger.record_intake(
      warehouse: "wh_a", shift_name: "night",
      occurred_at: "2026-12-09T01:30:00Z",
      zero_confirmed: true, parts: []
    )
    ledger.publish(reason: "reports")

    expect(ledger.reader.cell("wh_a", "2026-12-08", "night", "confirmed_zero")).to be_confirmed_zero
    expect(ledger.reader.cell("wh_a", day, "night", "counted")).to be_nil
    expect(ledger.version(1).cell("wh_a", "2026-12-08", "night")).to be_confirmed_zero
  end

  it "produces the same content digest whether or not a publish crashed first" do
    clean = WarehouseLedger::Ledger.new(
      warehouse_ids: %w[wh_a wh_b],
      cutover_hours: {"wh_a" => 6, "wh_b" => 6}
    )
    %w[wh_a wh_b].each do |warehouse|
      clean.register_roster(
        warehouse: warehouse, shift_name: "night",
        start_time: "2026-12-08T22:00:00Z", end_time: "2026-12-09T06:00:00Z",
        status: "scheduled"
      )
    end
    clean.record_intake(
      warehouse: "wh_a", shift_name: "night",
      occurred_at: "2026-12-09T01:30:00Z",
      zero_confirmed: false, parts: %w[p1]
    )
    clean.publish(reason: "reports")
    clean.record_transfer(
      transfer_id: "t1", part_id: "p1",
      from_warehouse: "wh_a", to_warehouse: "wh_b", to_shift: "night",
      occurred_at: "2026-12-09T03:00:00Z"
    )
    clean_receipt = clean.publish(reason: "correction")

    crashed = build_crashed_ledger

    expect(crashed.reader.current_version.digest).to eq(clean_receipt.digest)
    expect(crashed.materialized_grid).to eq(clean.materialized_grid)
  end

  def build_crashed_ledger
    other = described_class.new(
      warehouse_ids: %w[wh_a wh_b],
      cutover_hours: {"wh_a" => 6, "wh_b" => 6}
    )
    %w[wh_a wh_b].each do |warehouse|
      other.register_roster(
        warehouse: warehouse, shift_name: "night",
        start_time: "2026-12-08T22:00:00Z", end_time: "2026-12-09T06:00:00Z",
        status: "scheduled"
      )
    end
    other.record_intake(
      warehouse: "wh_a", shift_name: "night",
      occurred_at: "2026-12-09T01:30:00Z",
      zero_confirmed: false, parts: %w[p1]
    )
    other.publish(reason: "reports")
    other.record_transfer(
      transfer_id: "t1", part_id: "p1",
      from_warehouse: "wh_a", to_warehouse: "wh_b", to_shift: "night",
      occurred_at: "2026-12-09T03:00:00Z"
    )
    begin
      other.publish(reason: "correction", crash_after: 1)
    rescue WarehouseLedger::CrashError
      # power loss; retry below
    end
    other.publish(reason: "correction retry")
    other
  end
end
