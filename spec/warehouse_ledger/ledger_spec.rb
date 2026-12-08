# frozen_string_literal: true

require "warehouse_ledger"

RSpec.describe WarehouseLedger::Ledger do
  subject(:ledger) do
    described_class.new(
      warehouse_ids: %w[wh_a wh_b],
      cutover_hours: {"wh_a" => 6, "wh_b" => 6}
    )
  end

  let(:day) { Date.new(2026, 12, 8) }

  def night_rosters
    %w[wh_a wh_b].each do |warehouse|
      ledger.register_roster(
        warehouse: warehouse,
        shift_name: "night",
        start_time: "2026-12-08T22:00:00Z",
        end_time: "2026-12-09T06:00:00Z",
        status: "scheduled"
      )
    end
  end

  describe "wide-table versions" do
    before do
      night_rosters
      ledger.register_roster(
        warehouse: "wh_a", shift_name: "evening",
        start_time: "2026-12-08T18:00:00Z", end_time: "2026-12-08T21:00:00Z",
        status: "scheduled"
      )
      ledger.register_roster(
        warehouse: "wh_b", shift_name: "morning",
        start_time: "2026-12-08T07:00:00Z", end_time: "2026-12-08T12:00:00Z",
        status: "cancelled"
      )
      ledger.register_roster(
        warehouse: "wh_b", shift_name: "day",
        start_time: "2026-12-08T12:00:00Z", end_time: "2026-12-08T18:00:00Z",
        status: "scheduled"
      )
    end

    it "publishes a pre-redevelopment version without faking zero cells" do
      receipt = ledger.publish(reason: "before redevelopment")
      version = ledger.version(receipt.sequence)

      expect(version.cell("wh_a", day, "night", "unreported").state).to eq(:unreported)
      expect(version.cell("wh_b", day, "morning", "cancelled").state).to eq(:cancelled)
      expect(version.cell("wh_a", day, "night").value).to be_nil
      expect(receipt.cells_written).to eq(5)
      expect(ledger.reader.cell("wh_a", day, "night", "confirmed_zero")).to be_nil
    end

    it "keeps confirmed zero, unreported, cancelled and counted apart after correction" do
      ledger.publish(reason: "before redevelopment")

      ledger.record_intake(
        warehouse: "wh_a", shift_name: "night",
        occurred_at: "2026-12-09T01:30:00Z",
        zero_confirmed: false, parts: %w[p1 p2]
      )
      ledger.record_intake(
        warehouse: "wh_b", shift_name: "night",
        occurred_at: "2026-12-09T02:30:00Z",
        zero_confirmed: true, parts: []
      )
      ledger.record_intake(
        warehouse: "wh_b", shift_name: "day",
        occurred_at: "2026-12-08T17:00:00Z",
        zero_confirmed: true, parts: []
      )
      signed = ledger.publish(reason: "signed daily reports")

      expect(ledger.version(signed.sequence).cell("wh_b", day, "night").state).to eq(:confirmed_zero)

      ledger.record_transfer(
        transfer_id: "t1", part_id: "p1",
        from_warehouse: "wh_a", to_warehouse: "wh_b", to_shift: "night",
        occurred_at: "2026-12-09T03:00:00Z"
      )
      corrected = ledger.publish(reason: "transfer correction")
      final = ledger.version(corrected.sequence)

      expect(final.cell("wh_a", day, "night").to_h).to eq(
        state: :counted, count: 1, parts: %w[p2]
      )
      expect(final.cell("wh_b", day, "night").to_h).to eq(
        state: :counted, count: 1, parts: %w[p1]
      )
      expect(final.cell("wh_b", day, "day").state).to eq(:confirmed_zero)
      expect(final.cell("wh_a", day, "evening").state).to eq(:unreported)
      expect(final.cell("wh_b", day, "morning").state).to eq(:cancelled)
    end

    it "leaves unaffected shift columns and signed versions untouched" do
      before = ledger.publish(reason: "before redevelopment")

      ledger.record_intake(
        warehouse: "wh_a", shift_name: "night",
        occurred_at: "2026-12-09T01:30:00Z",
        zero_confirmed: false, parts: %w[p1 p2]
      )
      ledger.record_intake(
        warehouse: "wh_b", shift_name: "night",
        occurred_at: "2026-12-09T02:30:00Z",
        zero_confirmed: true, parts: []
      )
      ledger.record_intake(
        warehouse: "wh_b", shift_name: "day",
        occurred_at: "2026-12-08T17:00:00Z",
        zero_confirmed: true, parts: []
      )
      signed = ledger.publish(reason: "signed daily reports")

      ledger.record_transfer(
        transfer_id: "t1", part_id: "p1",
        from_warehouse: "wh_a", to_warehouse: "wh_b", to_shift: "night",
        occurred_at: "2026-12-09T03:00:00Z"
      )
      corrected = ledger.publish(reason: "transfer correction")
      signed_version = ledger.version(signed.sequence)
      corrected_version = ledger.version(corrected.sequence)

      expect(corrected_version.cell("wh_a", day, "evening")).to eq(signed_version.cell("wh_a", day, "evening"))
      expect(corrected_version.cell("wh_b", day, "day")).to eq(signed_version.cell("wh_b", day, "day"))
      expect(corrected_version.cell("wh_b", day, "morning")).to eq(signed_version.cell("wh_b", day, "morning"))
      expect(corrected_version.touched_keys.map(&:first).sort).to eq(%w[wh_a wh_b])

      # Previously signed versions remain byte-stable and retrievable.
      expect(ledger.version(before.sequence).digest).to eq(before.digest)
      expect(ledger.version(signed.sequence).digest).to eq(signed.digest)
      expect(ledger.version(signed.sequence).cell("wh_b", day, "night").state).to eq(:confirmed_zero)
      expect(ledger.events.count { |event| event[:type] == :intake }).to eq(3)
      expect(ledger.versions.map(&:sequence)).to eq([1, 2, 3])
    end

    it "rejects signing a second daily report for the same shift" do
      ledger.publish(reason: "before redevelopment")
      ledger.record_intake(
        warehouse: "wh_b", shift_name: "day",
        occurred_at: "2026-12-08T17:00:00Z",
        zero_confirmed: true, parts: []
      )

      expect {
        ledger.record_intake(
          warehouse: "wh_b", shift_name: "day",
          occurred_at: "2026-12-08T17:30:00Z",
          zero_confirmed: true, parts: []
        )
      }.to raise_error(WarehouseLedger::DuplicateEventError)
    end
  end

  describe "transfer corrections" do
    before do
      night_rosters
      ledger.record_intake(
        warehouse: "wh_a", shift_name: "night",
        occurred_at: "2026-12-09T01:30:00Z",
        zero_confirmed: false, parts: %w[p1 p2]
      )
      ledger.record_intake(
        warehouse: "wh_b", shift_name: "night",
        occurred_at: "2026-12-09T02:30:00Z",
        zero_confirmed: true, parts: []
      )
      ledger.publish(reason: "signed daily reports")
    end

    it "moves a part without ever double-counting or losing it" do
      snapshot_before = ledger.reader.snapshot

      expect(snapshot_before.owner_of("p1")).to eq(["wh_a", day, "night"])
      expect(snapshot_before.counted?("p1")).to be(true)

      ledger.record_transfer(
        transfer_id: "t1", part_id: "p1",
        from_warehouse: "wh_a", to_warehouse: "wh_b", to_shift: "night",
        occurred_at: "2026-12-09T03:00:00Z"
      )
      receipt = ledger.publish(reason: "transfer correction")
      snapshot_after = ledger.reader.snapshot

      expect(snapshot_after.owner_of("p1")).to eq(["wh_b", day, "night"])
      expect(snapshot_after.owner_of("p2")).to eq(["wh_a", day, "night"])
      expect(snapshot_after.single_ownership?).to be(true)
      expect(snapshot_before.version.sequence).to eq(1)
      expect(snapshot_after.version.sequence).to eq(2)
      expect(receipt.total_written).to eq(2)
      expect(receipt.full_cell_count).to eq(2)
      expect(ledger.materialized_grid).to eq(ledger.independent_recompute)

      owners = WarehouseLedger::WideTable.audit_ownership(ledger.materialized_grid)
      expect(owners.fetch("p1")).to eq(["wh_b", day, "night"])
    end

    it "rejects transfers of unknown parts, wrong owners and duplicate ids" do
      expect {
        ledger.record_transfer(
          transfer_id: "t9", part_id: "ghost",
          from_warehouse: "wh_a", to_warehouse: "wh_b", to_shift: "night",
          occurred_at: "2026-12-09T03:00:00Z"
        )
      }.to raise_error(WarehouseLedger::ReferenceError, /not owned/)

      expect {
        ledger.record_transfer(
          transfer_id: "t2", part_id: "p1",
          from_warehouse: "wh_b", to_warehouse: "wh_a", to_shift: "night",
          occurred_at: "2026-12-09T03:00:00Z"
        )
      }.to raise_error(WarehouseLedger::ReferenceError, /belongs to/)

      valid = {
        transfer_id: "t3", part_id: "p1",
        from_warehouse: "wh_a", to_warehouse: "wh_b", to_shift: "night",
        occurred_at: "2026-12-09T03:00:00Z"
      }
      ledger.record_transfer(valid)
      expect { ledger.record_transfer(valid) }.to raise_error(WarehouseLedger::DuplicateEventError)
    end
  end

  describe "crash during publish" do
    before do
      night_rosters
      ledger.record_intake(
        warehouse: "wh_a", shift_name: "night",
        occurred_at: "2026-12-09T01:30:00Z",
        zero_confirmed: false, parts: %w[p1 p2]
      )
      ledger.record_intake(
        warehouse: "wh_b", shift_name: "night",
        occurred_at: "2026-12-09T02:30:00Z",
        zero_confirmed: true, parts: []
      )
      ledger.publish(reason: "signed daily reports")
    end

    it "keeps the last signed version visible and retries to a single winner" do
      previous = ledger.reader.snapshot

      ledger.record_transfer(
        transfer_id: "t1", part_id: "p1",
        from_warehouse: "wh_a", to_warehouse: "wh_b", to_shift: "night",
        occurred_at: "2026-12-09T03:00:00Z"
      )

      expect {
        ledger.publish(reason: "correction", crash_after: 1)
      }.to raise_error(WarehouseLedger::CrashError)

      during = ledger.reader.snapshot
      expect(during.version.digest).to eq(previous.version.digest)
      expect(during.owner_of("p1")).to eq(["wh_a", day, "night"])
      expect(during.single_ownership?).to be(true)

      retried = ledger.publish(reason: "correction retry")
      after = ledger.reader.snapshot

      expect(retried.sequence).to eq(2)
      expect(after.version.digest).to eq(retried.digest)
      expect(after.owner_of("p1")).to eq(["wh_b", day, "night"])
      expect(after.single_ownership?).to be(true)
      expect(ledger.versions.map(&:sequence)).to eq([1, 2])
      expect(ledger.materialized_grid).to eq(ledger.independent_recompute)
    end

    it "serves consistent snapshots to concurrent readers across the crash" do
      ledger.record_transfer(
        transfer_id: "t1", part_id: "p1",
        from_warehouse: "wh_a", to_warehouse: "wh_b", to_shift: "night",
        occurred_at: "2026-12-09T03:00:00Z"
      )

      observations = []
      observations_mutex = Mutex.new
      stop = false
      stop_mutex = Mutex.new

      readers = Array.new(4) do
        Thread.new do
          loop do
            snapshot = ledger.reader.snapshot
            observations_mutex.synchronize do
              observations << [
                snapshot.version.sequence,
                snapshot.single_ownership?,
                snapshot.owner_of("p1")&.first
              ]
            end
            break if stop_mutex.synchronize { stop }
          end
        end
      end

      # Wait until running readers have observed the pre-correction version.
      sleep(0.001) until observations_mutex.synchronize {
        observations.any? { |row| row[0] == 1 }
      }

      begin
        ledger.publish(reason: "correction", crash_after: 1)
      rescue WarehouseLedger::CrashError
        # expected: power loss mid publish
      end
      retried = ledger.publish(reason: "correction retry")

      # Let readers observe the corrected version before releasing them.
      sleep(0.001) until observations_mutex.synchronize {
        observations.any? { |row| row[0] == retried.sequence }
      }
      stop_mutex.synchronize { stop = true }
      readers.each(&:join)

      expect(observations.map { |row| row[1] }.uniq).to eq([true])
      expect(observations.map { |row| row[0] }.uniq.sort).to eq([1, 2])

      owners_by_version = observations.group_by { |row| row[0] }.transform_values do |rows|
        rows.map { |row| row[2] }.uniq
      end
      expect(owners_by_version.fetch(1)).to eq(["wh_a"])
      expect(owners_by_version.fetch(2)).to eq(["wh_b"])
    end
  end

  describe "incremental writes" do
    it "only rewrites the shifts the intake and correction touch" do
      night_rosters
      first = ledger.publish(reason: "roster")
      expect(first.total_written).to eq(2)

      ledger.record_intake(
        warehouse: "wh_a", shift_name: "night",
        occurred_at: "2026-12-09T01:30:00Z",
        zero_confirmed: false, parts: %w[p1]
      )
      second = ledger.publish(reason: "intake")
      expect(second.total_written).to eq(1)
      expect(second.write_ratio).to eq(0.5)

      ledger.record_intake(
        warehouse: "wh_b", shift_name: "night",
        occurred_at: "2026-12-09T02:30:00Z",
        zero_confirmed: true, parts: []
      )
      third = ledger.publish(reason: "zero")
      expect(third.total_written).to eq(1)

      ledger.record_transfer(
        transfer_id: "t1", part_id: "p1",
        from_warehouse: "wh_a", to_warehouse: "wh_b", to_shift: "night",
        occurred_at: "2026-12-09T03:00:00Z"
      )
      fourth = ledger.publish(reason: "correction")
      expect(fourth.total_written).to eq(2)
      expect(ledger.materialized_grid).to eq(ledger.independent_recompute)
    end
  end
end
