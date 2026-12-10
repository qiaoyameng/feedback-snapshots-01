# frozen_string_literal: true

require_relative "../../lib/reconciliation"

module ScenarioSupport
  CUTOVER = "2026-09-01"
  SUPPLIER_A = "supplier-a"
  SUPPLIER_B = "supplier-b"
  SUPPLIER_C = "supplier-c"

  def build_registry
    registry = Reconciliation::TemplateRegistry.new
    registry.register(
      Reconciliation::TemplateVersion.new(
        supplier_id: SUPPLIER_A, version_id: "A-v0",
        effective_from: "2025-01-01", effective_until: "2025-12-31",
        interpretations: { "qty" => :legacy_quantity }
      )
    )
    registry.register(
      Reconciliation::TemplateVersion.new(
        supplier_id: SUPPLIER_A, version_id: "A-v1",
        effective_from: "2026-01-01", effective_until: "2026-08-31",
        interpretations: { "qty" => :net_quantity, "amount" => :amount }
      )
    )
    registry.register(
      Reconciliation::TemplateVersion.new(
        supplier_id: SUPPLIER_A, version_id: "A-v2",
        effective_from: "2026-09-01", effective_until: "2026-09-01",
        interpretations: { "qty" => :gross_quantity, "amount" => :amount }
      )
    )
    registry.register(
      Reconciliation::TemplateVersion.new(
        supplier_id: SUPPLIER_A, version_id: "A-v3",
        effective_from: "2026-09-02",
        interpretations: { "qty" => :gross_quantity, "amount" => :amount,
                           "lot" => :lot_number }
      )
    )
    registry.register(
      Reconciliation::TemplateVersion.new(
        supplier_id: SUPPLIER_B, version_id: "B-v1",
        effective_from: "2026-01-01",
        interpretations: { "qty" => :gross_quantity, "amount" => :amount }
      )
    )
    registry
  end

  # Old form signed the day before yesterday, received only on cutover day.
  def late_old_table
    Reconciliation::SourceTable.from_csv(
      table_id: "A-late-old", supplier_id: SUPPLIER_A,
      issue_date: "2026-08-30",
      csv_text: "\"\"\"Qty\"\"\",Amount\n10,100\n"
    )
  end

  def new_edition_table
    Reconciliation::SourceTable.from_csv(
      table_id: "A-new", supplier_id: SUPPLIER_A,
      issue_date: "2026-09-01",
      csv_text: "Qty,Amount\n12,120\n"
    )
  end

  def always_gross_table
    Reconciliation::SourceTable.from_csv(
      table_id: "B-new", supplier_id: SUPPLIER_B,
      issue_date: "2026-09-01",
      csv_text: "Qty,Amount\n20,200\n"
    )
  end

  # Two columns normalize to the same display heading; only B1 is the
  # approved original column allowed into the official books.
  def collision_table
    Reconciliation::SourceTable.from_csv(
      table_id: "A-collision", supplier_id: SUPPLIER_A,
      issue_date: "2026-09-01",
      csv_text: "Qty,\"\"\"Qty\"\"\"\n5,9\n",
      approved_header_coordinates: ["B1"]
    )
  end

  def unregistered_supplier_table
    Reconciliation::SourceTable.from_csv(
      table_id: "C-table", supplier_id: SUPPLIER_C,
      issue_date: "2026-09-01",
      csv_text: "Qty\n7\n"
    )
  end

  def undated_table
    Reconciliation::SourceTable.from_csv(
      table_id: "A-undated", supplier_id: SUPPLIER_A,
      issue_date: nil,
      csv_text: "Qty\n3\n"
    )
  end

  def manifest_page_one_old
    Reconciliation::SourceTable.from_csv(
      table_id: "A-page-1", supplier_id: SUPPLIER_A,
      issue_date: "2026-08-30",
      csv_text: "\"\"\"Qty\"\"\",Amount\n30,300\n"
    )
  end

  def manifest_page_two_new
    Reconciliation::SourceTable.from_csv(
      table_id: "A-page-2", supplier_id: SUPPLIER_A,
      issue_date: "2026-09-01",
      csv_text: "Qty,Amount\n40,400\n"
    )
  end

  def amendable_page_one
    Reconciliation::SourceTable.from_csv(
      table_id: "A-page-1-resigned", supplier_id: SUPPLIER_A,
      issue_date: "2026-09-02",
      csv_text: "Qty,Amount,lot\n33,330,L-7\n",
      approved_header_coordinates: ["A1"]
    )
  end
end
