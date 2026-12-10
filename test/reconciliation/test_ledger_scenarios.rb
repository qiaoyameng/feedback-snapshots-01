# frozen_string_literal: true

require_relative "mini_testcase"
require_relative "scenario_support"
require_relative "../../lib/reconciliation"

class LedgerScenarioTest
  include ReconciliationTestCase
  include ScenarioSupport

  def setup
    @registry = build_registry
    @ledger = Reconciliation::Ledger.new(@registry)
  end

  test :same_display_heading_index do
    @ledger.ingest(late_old_table, received_at: "2026-09-01T08:30:00Z")
    @ledger.ingest(new_edition_table, received_at: "2026-09-01T09:00:00Z")

    index = @ledger.heading_display_index
    assert_includes(index.keys, "qty")
    raw_headings = index["qty"].map { |pair| pair[:raw_heading] }
    assert_includes(raw_headings, '"Qty"')
    assert_includes(raw_headings, "Qty")
  end

  test :three_supplier_date_combinations_post_under_distinct_editions do
    late_entries = @ledger.ingest(late_old_table,
                                  received_at: "2026-09-01T08:30:00Z")
    new_entries = @ledger.ingest(new_edition_table,
                                 received_at: "2026-09-01T09:00:00Z")
    gross_entries = @ledger.ingest(always_gross_table,
                                   received_at: "2026-09-01T09:15:00Z")

    late_qty = late_entries.find { |entry| entry.cell_coordinate == "A2" }
    assert_equal(:net_quantity, late_qty.concept)
    assert_equal("A-v1", late_qty.version_id)
    assert_equal("2026-08", late_qty.period)
    assert_equal('"Qty"', late_qty.raw_heading)
    assert_equal("10", late_qty.value)
    assert(late_qty.posted?)

    new_qty = new_entries.find { |entry| entry.cell_coordinate == "A2" }
    assert_equal(:gross_quantity, new_qty.concept)
    assert_equal("A-v2", new_qty.version_id)
    assert_equal("2026-09", new_qty.period)

    other_qty = gross_entries.find { |entry| entry.cell_coordinate == "A2" }
    assert_equal(:gross_quantity, other_qty.concept)
    assert_equal("B-v1", other_qty.version_id)
    assert_equal(ScenarioSupport::SUPPLIER_B, other_qty.supplier_id)
  end

  test :sealed_snapshot_reopens_unchanged_after_late_receipt do
    @ledger.ingest(new_edition_table, received_at: "2026-08-31T20:00:00Z")
    sealed = @ledger.seal("evening-cut", sealed_at: "2026-08-31T20:05:00Z")
    sealed_ids = sealed.entries.map(&:entry_id)

    @ledger.ingest(late_old_table, received_at: "2026-09-01T08:30:00Z")
    reopened = @ledger.reopen("evening-cut")

    assert_equal(sealed_ids, reopened.entries.map(&:entry_id))
    assert_equal(sealed.entries, reopened.entries)
    assert_nil(reopened.find_entry("A-late-old:A2"))

    late_entry = @ledger.entries.find { |entry| entry.entry_id == "A-late-old:A2" }
    refute_nil(late_entry)
    assert_equal("2026-08", late_entry.period)
    assert_raises(FrozenError) { late_entry.instance_variable_set(:@concept, :x) }
  end

  test :two_pending_states_for_missing_registration_and_missing_issue_date do
    registration_pending =
      @ledger.ingest(unregistered_supplier_table,
                     received_at: "2026-09-01T10:00:00Z")
    date_pending =
      @ledger.ingest(undated_table, received_at: "2026-09-01T10:05:00Z")

    assert_equal(
      Reconciliation::PendingReason::TEMPLATE_REGISTRATION_MISSING,
      registration_pending.first.pending_reason
    )
    assert(registration_pending.first.pending?)
    assert_nil(registration_pending.first.version_id)
    assert_includes(registration_pending.first.pending_detail,
                    ScenarioSupport::SUPPLIER_C)

    assert_equal(
      Reconciliation::PendingReason::ISSUE_DATE_MISSING,
      date_pending.first.pending_reason
    )
    assert_nil(date_pending.first.period)
    assert_equal("3", date_pending.first.value)
  end

  test :heading_collision_only_approved_original_column_posts do
    entries = @ledger.ingest(collision_table,
                             received_at: "2026-09-01T11:00:00Z")
    blocked = entries.find { |entry| entry.cell_coordinate == "A2" }
    approved = entries.find { |entry| entry.cell_coordinate == "B2" }

    assert_equal(Reconciliation::PendingReason::HEADING_COLLISION,
                 blocked.pending_reason)
    assert_includes(blocked.pending_detail, "B1")
    assert_equal("Qty", blocked.raw_heading)
    assert_equal("5", blocked.value)
    assert_equal("A1", blocked.header_coordinate)

    assert(approved.posted?)
    assert_equal(:gross_quantity, approved.concept)
    assert_equal('"Qty"', approved.raw_heading)
    assert_equal("B1", approved.header_coordinate)
    assert_equal("9", approved.value)
  end

  test :evening_and_morning_checkpoints_trace_late_receipt_by_period do
    @ledger.ingest(new_edition_table, received_at: "2026-08-31T19:00:00Z")
    evening = @ledger.seal("evening", sealed_at: "2026-08-31T20:00:00Z")

    @ledger.ingest(late_old_table, received_at: "2026-09-01T08:30:00Z")
    morning = @ledger.seal("morning", sealed_at: "2026-09-01T09:00:00Z")

    diff = Reconciliation::Snapshot.diff(evening, morning)
    assert_equal([], diff[:removed])
    assert_equal(%w[2026-08], diff[:affected_periods])
    added = diff[:added]
    assert_equal(2, added.size)
    qty = added.find { |entry| entry.cell_coordinate == "A2" }
    assert_equal("A-late-old", qty.table_id)
    assert_equal('"Qty"', qty.raw_heading)
    assert_equal("10", qty.value)
    assert_equal(:net_quantity, qty.concept)
    assert_equal("A-v1", qty.version_id)
    assert_equal(evening.entries.size + 2, morning.entries.size)
  end
end
