# frozen_string_literal: true

require "warehouse_ledger"

RSpec.describe "WarehouseLedger scale requirements", :performance do
  # 200,000 roster rows spread over two warehouses and many business days.
  let(:row_count) { 200_000 }
  let(:warehouses) { %w[wh_a wh_b] }

  it "transfers one part with under a tenth of full-resend writes and matches recompute" do
    ledger = WarehouseLedger::Ledger.new(
      warehouse_ids: warehouses,
      cutover_hours: {"wh_a" => 6, "wh_b" => 6}
    )

    row_count.times do |index|
      warehouse = warehouses[index % warehouses.length]
      ledger.register_roster(
        warehouse: warehouse,
        shift_name: "shift-#{index}",
        start_time: "2026-12-08T22:00:00Z",
        end_time: "2026-12-09T06:00:00Z",
        status: "scheduled"
      )
    end

    # A spread of signed reports: counted, confirmed zero and left unreported.
    ledger.record_intake(
      warehouse: "wh_a", shift_name: "shift-0",
      occurred_at: "2026-12-09T01:00:00Z",
      zero_confirmed: false, parts: %w[part-x part-y]
    )
    ledger.record_intake(
      warehouse: "wh_b", shift_name: "shift-1",
      occurred_at: "2026-12-09T02:00:00Z",
      zero_confirmed: true, parts: []
    )

    base = ledger.publish(reason: "baseline wide table")
    expect(base.full_cell_count).to eq(row_count)
    expect(base.total_written).to eq(row_count)

    ledger.record_transfer(
      transfer_id: "transfer-x", part_id: "part-x",
      from_warehouse: "wh_a", to_warehouse: "wh_b", to_shift: "shift-1",
      occurred_at: "2026-12-09T03:00:00Z"
    )
    correction = ledger.publish(reason: "one-part transfer correction")

    expect(correction.total_written).to eq(2)
    expect(correction.full_cell_count).to eq(row_count)
    expect(correction.write_ratio).to be < 0.1
    expect(correction.write_ratio).to eq(2.0 / row_count)

    final_grid = ledger.materialized_grid
    expect(final_grid).to eq(ledger.independent_recompute)

    owners = WarehouseLedger::WideTable.audit_ownership(final_grid)
    expect(owners.fetch("part-x")).to eq(["wh_b", Date.new(2026, 12, 8), "shift-1"])
    expect(owners.fetch("part-y")).to eq(["wh_a", Date.new(2026, 12, 8), "shift-0"])

    snapshot = ledger.reader.snapshot
    expect(snapshot.single_ownership?).to be(true)
    expect(snapshot.ownership_index.values).to all(have_attributes(length: 1))
  end
end
