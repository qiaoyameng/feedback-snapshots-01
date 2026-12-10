# frozen_string_literal: true

require_relative "mini_testcase"
require_relative "../../lib/reconciliation"

class ReconciliationModelTest
  include ReconciliationTestCase

  test :heading_keeps_raw_and_normalizes_display do
    quoted = Reconciliation::Heading.new('"Qty"')
    plain = Reconciliation::Heading.new("Qty")
    padded = Reconciliation::Heading.new(" qty ")

    assert_equal('"Qty"', quoted.raw)
    assert_equal("qty", quoted.display)
    assert_equal(quoted.display, plain.display)
    assert_equal(plain.display, padded.display)
    refute(quoted == plain)
  end

  test :column_letters_follow_spreadsheet_coordinates do
    assert_equal("A", Reconciliation::SourceColumn.letter_for(0))
    assert_equal("Z", Reconciliation::SourceColumn.letter_for(25))
    assert_equal("AA", Reconciliation::SourceColumn.letter_for(26))
    assert_equal("AB", Reconciliation::SourceColumn.letter_for(27))
  end

  test :source_table_retains_coordinates_values_and_approval do
    table =
      Reconciliation::SourceTable.from_csv(
        table_id: "T-1", supplier_id: "s-1", issue_date: "2026-09-01",
        csv_text: "Qty,\"\"\"Qty\"\"\"\n1,2\n3,4\n",
        approved_header_coordinates: ["B1"]
      )

    assert_equal("2026-09", table.period)
    assert_equal(["A1", "B1"], table.columns.map(&:header_coordinate))
    assert_equal([false, true], table.columns.map(&:approved))
    assert_equal(1, table.collision_groups.select { |_, group| group.size > 1 }.size)

    cell = table.each_cell.find { |item| item.coordinate == "B3" }
    assert_equal("4", cell.value)
    assert_equal('"Qty"', cell.raw_heading)
  end

  test :source_table_allows_missing_issue_date do
    table =
      Reconciliation::SourceTable.from_csv(
        table_id: "T-2", supplier_id: "s-1", issue_date: nil,
        csv_text: "Qty\n1\n"
      )

    assert(table.issue_date_missing?)
    assert_nil(table.period)
  end

  test :registry_picks_newest_effective_edition do
    registry = Reconciliation::TemplateRegistry.new
    registry.register(
      Reconciliation::TemplateVersion.new(
        supplier_id: "s-1", version_id: "v-old",
        effective_from: "2026-01-01", effective_until: "2026-08-31",
        interpretations: { "qty" => :net_quantity }
      )
    )
    registry.register(
      Reconciliation::TemplateVersion.new(
        supplier_id: "s-1", version_id: "v-new",
        effective_from: "2026-09-01",
        interpretations: { "qty" => :gross_quantity }
      )
    )

    assert_equal(:net_quantity,
                 registry.interpretation_for("s-1", "qty", "2026-08-31"))
    assert_equal(:gross_quantity,
                 registry.interpretation_for("s-1", "qty", "2026-09-01"))
    assert_nil(registry.interpretation_for("s-2", "qty", "2026-09-01"))
  end
end
