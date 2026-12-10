# -*- coding: utf-8 -*-
# frozen_string_literal: true

require_relative "../helper"
require "csv/ledger"

class TestCSVLedger < Test::Unit::TestCase
  Ledger = CSV::Ledger
  Amount = CSV::Ledger::Amount
  Error = CSV::Ledger::Error

  def setup
    @ledger = Ledger.new
  end

  def amount(value)
    Amount.parse(value).to_s
  end

  def financials(statement)
    {
      line_count: statement.line_count,
      referenced_line_count: statement.referenced_line_count,
      net: amount(statement.net),
      tax: amount(statement.tax),
      total: amount(statement.total),
      gross: amount(statement.gross),
      pending_amount: amount(statement.pending_amount),
      applied_corrections: statement.applied_corrections,
      applied_waivers: statement.applied_waivers,
      applied_adjustments: statement.applied_adjustments,
    }
  end

  def june_ledger(id: "JUN-1", correction: nil)
    Ledger::LedgerVersion.new(
      id: id,
      period: "2026-06",
      tax_profile: :exclusive,
      signed_total: "300",
      entries: [
        {
          sequence: 1,
          receipt_number: "R-100",
          amount: "100",
          tax: "10",
          occurred_on: "2026-06-03",
        },
        {
          sequence: 2,
          receipt_number: "R-200",
          amount: "200",
          tax: "20",
          occurred_on: "2026-06-04",
        },
      ],
    )
  end

  def july_ledger(id: "JUL-1")
    Ledger::LedgerVersion.new(
      id: id,
      period: "2026-07",
      tax_profile: :inclusive,
      signed_total: "226",
      entries: [
        {
          sequence: 1,
          receipt_number: "R-100",
          amount: "113",
          tax: "13",
          occurred_on: "2026-07-03",
        },
        {
          sequence: 2,
          receipt_number: "R-200",
          amount: "113",
          tax: "13",
          occurred_on: "2026-07-04",
        },
      ],
    )
  end

  def import_june(id: "JUN-1")
    @ledger.import_ledger(**june_ledger(id: id).to_h)
  end

  def import_july(id: "JUL-1")
    @ledger.import_ledger(**july_ledger(id: id).to_h)
  end

  def test_exclusive_and_inclusive_ledgers_share_receipt_numbers
    import_june
    import_july

    june = @ledger.statement("2026-06")
    july = @ledger.statement("2026-07")

    assert_equal("30.00", amount(june.tax))
    assert_equal("330.00", amount(june.gross))
    assert_equal("300.00", amount(june.total))
    assert_equal("200.00", amount(july.net))
    assert_equal("226.00", amount(july.total))
    assert_equal("226.00", amount(july.gross))
    assert_equal(%w[R-100 R-200], july.receipt_numbers)
    assert_equal(:exclusive, june.ledger_versions.first.tax_profile)
    assert_equal(:inclusive, july.ledger_versions.first.tax_profile)
  end

  def test_daily_requires_a_ready_monthly_approval
    import_june

    error = assert_raise(Ledger::MonthNotApproved) do
      @ledger.daily("2026-06", "2026-06-03")
    end
    assert_match(/has not been approved/, error.message)

    @ledger.issue("2026-06")
    import_july
    daily = @ledger.daily("2026-06", "2026-06-03")
    assert_equal(1, daily.lines.size)
    assert_equal("100.00", amount(daily.net))
    assert_equal("10.00", amount(daily.tax))
  end

  def test_later_events_make_monthly_approval_stale
    import_june
    @ledger.issue("2026-06")
    @ledger.add_waiver(
      id: "W-JUN",
      period: "2026-06",
      ledger_id: "JUN-1",
      sequence: 1,
      net: "80",
    )

    assert_raise(Ledger::MonthNotApproved) do
      @ledger.daily("2026-06", "2026-06-03")
    end
    issued = @ledger.issue("2026-06")
    daily = @ledger.daily("2026-06", "2026-06-03")
    assert_equal("80.00", amount(daily.net))
    assert_equal(:ready, issued.status)
  end

  def test_pending_monthly_cannot_release_daily
    @ledger.add_waiver(
      id: "W-JUN",
      period: "2026-06",
      ledger_id: "JUN-2",
      sequence: 1,
      net: "80",
    )
    import_june

    pending = @ledger.issue("2026-06")

    assert_true(pending.pending?)
    assert_equal("80.00", amount(pending.pending_amount))
    assert_raise(Ledger::MonthNotApproved) do
      @ledger.daily("2026-06", "2026-06-03")
    end
  end

  def test_correction_before_ledger_discloses_pending_then_applies
    @ledger.add_correction(
      id: "C-JUN",
      period: "2026-06",
      ledger_id: "JUN-1",
      sequence: 2,
      amount: "150",
      original: "200",
      tax: "20",
    )

    pending = @ledger.statement("2026-06")
    assert_equal(:pending, pending.status)
    assert_equal("150.00", amount(pending.pending_amount))
    assert_equal(:missing_ledger, pending.pending.first[:reason])
    assert_equal(0, pending.line_count)

    import_june
    ready = @ledger.statement("2026-06")

    assert_equal(:ready, ready.status)
    assert_equal(0, ready.pending.size)
    assert_equal(2, ready.line_count)
    assert_equal(1, ready.referenced_line_count)
    assert_equal("150.00", amount(ready.line(2)[:net]))
    assert_equal("20.00", amount(ready.line(2)[:tax]))
    assert_equal("150.00", amount(ready.line(2)[:total]))
    assert_equal("250.00", amount(ready.total))
    assert_equal("280.00", amount(ready.gross))
  end

  def test_correction_only_changes_referenced_line_and_total_of_its_month
    @ledger.add_correction(
      id: "C-JUN",
      period: "2026-06",
      ledger_id: "JUN-1",
      sequence: 2,
      amount: "150",
    )
    @ledger.add_waiver(
      id: "W-JUN",
      period: "2026-06",
      ledger_id: "JUN-1",
      sequence: 1,
      net: "80",
    )
    import_july
    july_before = @ledger.statement("2026-07")

    import_june
    june_after = @ledger.statement("2026-06")
    july_after = @ledger.statement("2026-07")

    assert_equal(2, june_after.referenced_line_count)
    assert_equal("230.00", amount(june_after.net))
    assert_equal("230.00", amount(june_after.total))
    assert_equal("260.00", amount(june_after.gross))
    assert_equal(financials(july_before), financials(july_after))
  end

  def test_correction_tax_is_controlled_by_the_signed_ledger
    import_june
    @ledger.add_correction(
      id: "C-JUN",
      period: "2026-06",
      ledger_id: "JUN-1",
      sequence: 1,
      amount: "90",
      tax: "99",
    )

    error = assert_raise(Ledger::TaxMismatch) do
      @ledger.statement("2026-06")
    end
    assert_match(/signed ledger tax/, error.message)
  end

  def test_correction_never_recalculates_ledger_tax
    import_june
    @ledger.add_correction(
      id: "C-JUN",
      period: "2026-06",
      ledger_id: "JUN-1",
      sequence: 1,
      amount: "90",
      tax: "10",
    )

    june = @ledger.statement("2026-06")
    line = june.line(1)
    assert_equal("90.00", amount(line[:net]))
    assert_equal("10.00", amount(line[:tax]))
    assert_equal("90.00", amount(line[:total]))
    assert_equal("100.00", amount(line[:gross]))
  end

  def test_inclusive_correction_changes_printed_amount_and_keeps_tax
    import_july
    @ledger.add_correction(
      id: "C-JUL",
      period: "2026-07",
      ledger_id: "JUL-1",
      sequence: 2,
      amount: "90",
      original: "113",
      tax: "13",
    )

    july = @ledger.statement("2026-07")
    line = july.line(2)
    assert_equal("77.00", amount(line[:net]))
    assert_equal("13.00", amount(line[:tax]))
    assert_equal("90.00", amount(line[:total]))
  end

  def test_waiver_changes_net_only_and_is_idempotent
    @ledger.add_waiver(
      id: "W-JUN",
      period: "2026-06",
      ledger_id: "JUN-1",
      sequence: 1,
      net: "80",
    )
    import_june
    @ledger.add_waiver(
      id: "W-JUN",
      period: "2026-06",
      ledger_id: "JUN-1",
      sequence: 1,
      net: "80",
    )

    june = @ledger.statement("2026-06")
    line = june.line(1)
    assert_equal("80.00", amount(line[:net]))
    assert_equal("10.00", amount(line[:tax]))
    assert_equal("80.00", amount(line[:total]))
    assert_equal("90.00", amount(line[:gross]))
    assert_equal(["W-JUN"], june.applied_waivers)
    assert_equal(1, @ledger.events.count { |event| event.type == :waiver })
  end

  def test_waiver_reduction_uses_signed_net
    import_june
    @ledger.add_waiver(
      id: "W-JUN",
      period: "2026-06",
      ledger_id: "JUN-1",
      sequence: 2,
      reduction: "50",
    )

    june = @ledger.statement("2026-06")
    assert_equal("150.00", amount(june.line(2)[:net]))
    assert_equal("20.00", amount(june.line(2)[:tax]))
  end

  def test_same_correction_number_may_target_another_period
    import_june
    import_july
    june_cut = @ledger.cut
    june_issue = @ledger.issue("2026-06")
    july_cut = @ledger.cut
    july_issue = @ledger.issue("2026-07")

    @ledger.add_correction(
      id: "C-1",
      period: "2026-06",
      ledger_id: "JUN-1",
      sequence: 1,
      amount: "90",
    )
    @ledger.add_correction(
      id: "C-1",
      period: "2026-07",
      ledger_id: "JUL-1",
      sequence: 1,
      amount: "100",
    )

    reopened_june = @ledger.reopen(june_issue.id)
    reopened_july = @ledger.reopen(july_issue.id)
    assert_equal(june_issue.to_h, reopened_june.to_h)
    assert_equal(july_issue.to_h, reopened_july.to_h)
    assert_equal(june_cut, reopened_june.cut)
    assert_equal(july_cut, reopened_july.cut)

    current_june = @ledger.statement("2026-06")
    current_july = @ledger.statement("2026-07")
    assert_equal(["C-1"], current_june.applied_corrections)
    assert_equal(["C-1"], current_july.applied_corrections)
  end

  def test_trace_reports_tax_profiles_and_exact_corrections
    import_june
    @ledger.add_correction(
      id: "C-JUN",
      period: "2026-06",
      ledger_id: "JUN-1",
      sequence: 1,
      amount: "90",
      original: "100",
      tax: "10",
    )

    trace = @ledger.trace("2026-06")
    assert_equal([:exclusive], trace[:tax_profiles])
    assert_equal("JUN-1", trace[:ledgers].first[:id])
    detail = trace[:correction_details].first
    assert_equal("C-JUN", detail[:id])
    assert_equal(:amount, detail[:column])
    assert_equal("90.00", amount(detail[:amount]))
    assert_equal("100.00", amount(detail[:original]))
    assert_equal("10.00", amount(detail[:tax]))
  end

  def test_superseded_ledger_leaves_citation_pending
    import_june(id: "JUN-1")
    @ledger.add_correction(
      id: "C-JUN",
      period: "2026-06",
      ledger_id: "JUN-1",
      sequence: 1,
      amount: "90",
    )
    old_cut = @ledger.cut
    old_statement = @ledger.statement("2026-06")
    assert_equal(1, old_statement.referenced_line_count)

    import_june(id: "JUN-2")
    current = @ledger.statement("2026-06")

    assert_true(current.pending?)
    assert_equal(:superseded_ledger, current.pending.first[:reason])
    assert_equal("90.00", amount(current.pending_amount))
    assert_equal("JUN-2", current.ledger_versions.first.id)
    assert_equal(old_statement.to_h, @ledger.statement("2026-06", cut: old_cut).to_h)
  end

  def test_cross_period_adjustment_requires_equal_deduct_and_add
    assert_raise(Ledger::InvalidAdjustment) do
      @ledger.add_adjustment(
        id: "A-1",
        source_period: "2026-06",
        target_period: "2026-07",
        source_ledger_id: "JUN-1",
        target_ledger_id: "JUL-1",
        source_sequence: 2,
        target_sequence: 2,
        deduct: "200",
        add: "100",
      )
    end
    assert_equal(0, @ledger.cut)
  end

  def test_cross_period_adjustment_waits_for_both_periods
    @ledger.add_adjustment(
      id: "A-1",
      source_period: "2026-06",
      target_period: "2026-07",
      source_ledger_id: "JUN-1",
      target_ledger_id: "JUL-1",
      source_sequence: 2,
      target_sequence: 2,
      deduct: "200",
      add: "200",
    )
    import_july
    july = @ledger.issue("2026-07")

    assert_equal(:ready, july.status)
    assert_true(july.applied_adjustments.empty?)
    assert_equal(:missing_ledger, july.blocked_adjustments.first[:reason])
    assert_equal("200.00", amount(july.net))
    assert_equal("226.00", amount(july.total))

    import_june
    june = @ledger.statement("2026-06")
    assert_equal(["A-1"], june.applied_adjustments)
    assert_equal("100.00", amount(june.net))
    assert_equal("100.00", amount(june.total))
    assert_equal("130.00", amount(june.gross))

    july_after = @ledger.statement("2026-07")
    assert_equal(["A-1"], july_after.applied_adjustments)
    assert_equal("400.00", amount(july_after.net))
    assert_equal("426.00", amount(july_after.total))
  end

  def test_adjustment_is_held_while_source_has_pending_waiver
    @ledger.add_waiver(
      id: "W-JUN",
      period: "2026-06",
      ledger_id: "JUN-2",
      sequence: 1,
      net: "80",
    )
    @ledger.add_adjustment(
      id: "A-1",
      source_period: "2026-06",
      target_period: "2026-07",
      source_ledger_id: "JUN-1",
      target_ledger_id: "JUL-1",
      source_sequence: 2,
      target_sequence: 2,
      deduct: "200",
      add: "200",
    )
    import_june
    import_july

    june = @ledger.statement("2026-06")
    july = @ledger.statement("2026-07")
    assert_equal(:source_pending, june.blocked_adjustments.first[:reason])
    assert_equal(:source_pending, july.blocked_adjustments.first[:reason])
  end

  def test_batch_staging_never_publishes_one_side
    batch = Ledger::Batch.new(
      id: "B-1",
      expected_periods: %w[2026-06 2026-07],
      signed_total: "526",
      signature: "SIG-1",
    )
    @ledger.stage_ledger(batch, june_ledger)
    assert_equal(0, @ledger.cut)
    assert_equal(0, @ledger.statement("2026-06").line_count)
    assert_equal(0, @ledger.statement("2026-07").line_count)

    recovery = @ledger.recover(batch)
    assert_equal(:incomplete, recovery[:status])
    assert_equal(0, recovery[:postings])
    assert_equal(["2026-07"], recovery[:missing_periods])
    assert_equal(0, @ledger.statement("2026-06").line_count)

    @ledger.stage_ledger(batch, july_ledger)
    recovery = @ledger.recover(batch)
    assert_equal(:committed, recovery[:status])
    assert_equal(1, recovery[:postings])
    assert_equal(1, @ledger.events.size)
    assert_equal(2, @ledger.statement("2026-06").line_count)
    assert_equal(2, @ledger.statement("2026-07").line_count)
    assert_equal(:committed, @ledger.recover(batch)[:status])
  end

  def test_batch_rejects_a_mismatched_own_total_without_posting
    batch = Ledger::Batch.new(
      id: "B-1",
      expected_periods: %w[2026-06 2026-07],
      signed_total: "999",
    )
    @ledger.stage_batch(batch, [june_ledger, july_ledger])

    assert_raise(Ledger::SignedTotalMismatch) do
      @ledger.commit_batch("B-1")
    end
    assert_equal(0, @ledger.cut)
    assert_equal([], @ledger.issued_statements)
    assert_equal(0, @ledger.statement("2026-06").line_count)
  end

  def test_issued_history_reopens_at_its_original_cut
    import_june
    issued = @ledger.issue("2026-06")
    assert_equal(:ready, issued.status)

    @ledger.add_waiver(
      id: "W-JUN",
      period: "2026-06",
      ledger_id: "JUN-1",
      sequence: 1,
      net: "80",
    )

    reopened = @ledger.reopen(issued.id)
    assert_equal(issued.to_h, reopened.to_h)
    assert_equal("300.00", amount(reopened.total))
    assert_equal("330.00", amount(reopened.gross))
    assert_equal("280.00", amount(@ledger.statement("2026-06").total))
    assert_equal("310.00", amount(@ledger.statement("2026-06").gross))
  end

  def test_recovery_verifies_only_two_lines_and_batch_total
    batch = Ledger::Batch.new(
      id: "B-1",
      expected_periods: %w[2026-06 2026-07],
      signed_total: "526",
    )
    @ledger.import_batch(batch, [june_ledger, july_ledger])
    @ledger.add_adjustment(
      id: "A-1",
      source_period: "2026-06",
      target_period: "2026-07",
      source_ledger_id: "JUN-1",
      target_ledger_id: "JUL-1",
      source_sequence: 2,
      target_sequence: 2,
      deduct: "200",
      add: "200",
    )

    result = @ledger.verify_recovery(batch, adjustment: "A-1")
    assert_equal(2, result[:lines].size)
    assert_equal("526.00", amount(result[:batch_total]))

    assert_equal(1, @ledger.audit.reads_for(:batch))
    assert_equal(1, @ledger.audit.reads_for("2026-06"))
    assert_equal(1, @ledger.audit.reads_for("2026-07"))
    assert_equal(0, @ledger.audit.reads_for("2026-05"))
    assert_equal(0, @ledger.audit.reads_for("2026-08"))
    assert_equal(3, @ledger.audit.reads.size)
  end

  def test_missing_month_can_be_stated_but_not_issued
    statement = @ledger.statement("2026-06")
    assert_true(statement.missing?)
    assert_equal(0, statement.line_count)
    assert_raise(Ledger::IncompleteImport) do
      @ledger.issue("2026-06")
    end
    assert_equal([], @ledger.issued_statements)
  end

  def test_recovery_rejects_unknown_batch_instead_of_passing_zero
    batch = Ledger::Batch.new(
      id: "B-404",
      expected_periods: %w[2026-06 2026-07],
      signed_total: "526",
    )
    assert_raise(Ledger::IncompleteImport) do
      @ledger.verify_recovery(batch)
    end
    assert_equal(0, @ledger.audit.reads.size)
  end

  def test_duplicate_ledger_edition_is_rejected
    import_june
    assert_raise(Ledger::DuplicateLedger) do
      import_june
    end
  end

  def test_ambiguous_receipt_number_stays_pending
    ledger = Ledger::LedgerVersion.new(
      id: "JUN-1",
      period: "2026-06",
      tax_profile: :exclusive,
      signed_total: "200",
      entries: [
        {sequence: 1, receipt_number: "R-1", amount: "100", tax: "10"},
        {sequence: 2, receipt_number: "R-1", amount: "100", tax: "10"},
      ],
    )
    @ledger.import_ledger(**ledger.to_h)
    @ledger.add_correction(
      id: "C-1",
      period: "2026-06",
      ledger_id: "JUN-1",
      receipt_number: "R-1",
      amount: "90",
    )

    statement = @ledger.statement("2026-06")
    assert_true(statement.pending?)
    assert_equal(:unmatched_line, statement.pending.first[:reason])
    assert_equal(0, statement.referenced_line_count)
  end
end
