# frozen_string_literal: true

require "warehouse_ledger"

RSpec.describe WarehouseLedger::Version do
  subject(:ledger) do
    WarehouseLedger::Ledger.new(
      warehouse_ids: %w[wh_a wh_b],
      cutover_hours: {"wh_a" => 6, "wh_b" => 6}
    )
  end

  let(:day) { Date.new(2026, 12, 8) }

  before do
    %w[wh_a wh_b].each do |warehouse|
      ledger.register_roster(
        warehouse: warehouse, shift_name: "night",
        start_time: "2026-12-08T22:00:00Z", end_time: "2026-12-09T06:00:00Z",
        status: "scheduled"
      )
    end
    ledger.publish(reason: "before redevelopment")
    ledger.record_intake(
      warehouse: "wh_a", shift_name: "night",
      occurred_at: "2026-12-09T01:30:00Z",
      zero_confirmed: false, parts: %w[p1]
    )
    ledger.record_intake(
      warehouse: "wh_b", shift_name: "night",
      occurred_at: "2026-12-09T02:30:00Z",
      zero_confirmed: true, parts: []
    )
    ledger.publish(reason: "signed reports")
    ledger.record_transfer(
      transfer_id: "t1", part_id: "p1",
      from_warehouse: "wh_a", to_warehouse: "wh_b", to_shift: "night",
      occurred_at: "2026-12-09T03:00:00Z"
    )
    ledger.publish(reason: "correction")
  end

  it "chains immutable versions with parent pointers and distinct digests" do
    versions = ledger.versions

    expect(versions.map(&:sequence)).to eq([1, 2, 3])
    expect(versions.map(&:parent_sequence)).to eq([nil, 1, 2])
    expect(versions.map(&:digest).uniq.length).to eq(3)
    expect(versions).to all(be_frozen)
    expect(versions.first.cells).to be_frozen
  end

  it "preserves the pre-correction ownership in the earlier signed version" do
    signed = ledger.version(2)
    corrected = ledger.version(3)

    expect(signed.cell("wh_a", day, "night").parts).to eq(%w[p1])
    expect(signed.cell("wh_b", day, "night")).to be_confirmed_zero
    expect(corrected.cell("wh_a", day, "night")).to be_confirmed_zero
    expect(corrected.cell("wh_b", day, "night").parts).to eq(%w[p1])

    expect {
      signed.instance_variable_get(:@cells)["wh_a"] = {}
    }.to raise_error(FrozenError)
  end

  it "renders JSON-safe output including the delta coordinates" do
    rendered = ledger.version(3).to_h

    expect(rendered[:sequence]).to eq(3)
    expect(rendered[:touched_keys]).to include(
      ["wh_a", "2026-12-08", "night"],
      ["wh_b", "2026-12-08", "night"]
    )
    expect { JSON.generate(rendered) }.not_to raise_error
  end
end
