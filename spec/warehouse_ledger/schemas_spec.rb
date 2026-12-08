# frozen_string_literal: true

require "warehouse_ledger"

RSpec.describe WarehouseLedger::Schemas do
  subject(:schemas) { described_class.build(%w[wh_a wh_b]) }

  describe "roster validation" do
    let(:valid) do
      {
        warehouse: "wh_a",
        shift_name: "night",
        start_time: "2026-12-08T22:00:00Z",
        end_time: "2026-12-09T06:00:00Z",
        status: "scheduled"
      }
    end

    it "coerces string params into typed values through Dry::Schema" do
      data = schemas.call_roster(valid)

      expect(data[:warehouse]).to eq("wh_a")
      expect(data[:start_time]).to eq(Time.utc(2026, 12, 8, 22))
      expect(data[:end_time]).to eq(Time.utc(2026, 12, 9, 6))
      expect(data[:status]).to eq("scheduled")
    end

    it "rejects unknown warehouses, bad timestamps and bad statuses" do
      expect {
        schemas.call_roster(valid.merge(warehouse: "wh_x"))
      }.to raise_error(WarehouseLedger::ValidationError) do |error|
        expect(error.result.errors.to_h).to have_key(:warehouse)
      end

      expect {
        schemas.call_roster(valid.merge(start_time: "not-a-time"))
      }.to raise_error(WarehouseLedger::ValidationError)

      expect {
        schemas.call_roster(valid.merge(status: "paused"))
      }.to raise_error(WarehouseLedger::ValidationError)
    end

    it "rejects shifts whose end is not after their start" do
      expect {
        schemas.call_roster(valid.merge(end_time: "2026-12-08T21:00:00Z"))
      }.to raise_error(WarehouseLedger::ValidationError) do |error|
        expect(error.result.errors.to_h).to have_key(:end_time)
      end
    end
  end

  describe "intake validation" do
    let(:valid) do
      {
        warehouse: "wh_a",
        shift_name: "night",
        occurred_at: "2026-12-09T01:30:00Z",
        zero_confirmed: "false",
        parts: %w[p1 p2]
      }
    end

    it "coerces booleans and defaults a missing parts list" do
      data = schemas.call_intake(valid)

      expect(data[:zero_confirmed]).to be(false)
      expect(data[:occurred_at]).to eq(Time.utc(2026, 12, 9, 1, 30))
      expect(schemas.call_intake(valid.merge(zero_confirmed: "true", parts: []))[:zero_confirmed]).to be(true)
      expect(schemas.call_intake(valid.merge(zero_confirmed: "true").tap { |h| h.delete(:parts) })[:parts]).to eq([])
    end

    it "rejects a confirmed zero that still lists parts" do
      expect {
        schemas.call_intake(valid.merge(zero_confirmed: "true", parts: %w[p1]))
      }.to raise_error(WarehouseLedger::ValidationError) do |error|
        expect(error.result.errors.to_h).to have_key(:zero_confirmed)
      end
    end

    it "rejects an unconfirmed empty intake (the missing 0 distinction)" do
      expect {
        schemas.call_intake(valid.merge(zero_confirmed: "false", parts: []))
      }.to raise_error(WarehouseLedger::ValidationError) do |error|
        expect(error.result.errors.to_h).to have_key(:zero_confirmed)
      end
    end

    it "rejects duplicated part ids and blank parts" do
      expect {
        schemas.call_intake(valid.merge(parts: %w[p1 p1]))
      }.to raise_error(WarehouseLedger::ValidationError) do |error|
        expect(error.result.errors.to_h).to have_key(:parts)
      end

      expect {
        schemas.call_intake(valid.merge(parts: [""]))
      }.to raise_error(WarehouseLedger::ValidationError)
    end
  end

  describe "transfer validation" do
    let(:valid) do
      {
        transfer_id: "t1",
        part_id: "p1",
        from_warehouse: "wh_a",
        to_warehouse: "wh_b",
        to_shift: "night",
        occurred_at: "2026-12-09T03:00:00Z"
      }
    end

    it "coerces an optional business day" do
      data = schemas.call_transfer(valid.merge(business_day: "2026-12-08"))

      expect(data[:business_day]).to eq(Date.new(2026, 12, 8))
    end

    it "rejects same-warehouse transfers" do
      expect {
        schemas.call_transfer(valid.merge(to_warehouse: "wh_a"))
      }.to raise_error(WarehouseLedger::ValidationError) do |error|
        expect(error.result.errors.to_h).to have_key(:to_warehouse)
      end
    end

    it "rejects a blank transfer id" do
      expect {
        schemas.call_transfer(valid.merge(transfer_id: ""))
      }.to raise_error(WarehouseLedger::ValidationError)
    end
  end
end
