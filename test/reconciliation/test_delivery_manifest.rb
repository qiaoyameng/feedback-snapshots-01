# frozen_string_literal: true

require_relative "mini_testcase"
require_relative "scenario_support"
require_relative "../../lib/reconciliation"

class DeliveryManifestTest
  include ReconciliationTestCase
  include ScenarioSupport

  def setup
    @registry = build_registry
  end

  def build_manifest
    Reconciliation::Delivery::DeliveryManifest.new(
      manifest_id: "M-1", supplier_id: ScenarioSupport::SUPPLIER_A,
      candidate_version_ids: %w[A-v1 A-v2 A-v3], registry: @registry
    )
  end

  test :candidate_list_is_limited_to_three do
    assert_raises(Reconciliation::Delivery::DeliveryManifest::CandidateLimitExceeded) do
      Reconciliation::Delivery::DeliveryManifest.new(
        manifest_id: "M-bad", supplier_id: ScenarioSupport::SUPPLIER_A,
        candidate_version_ids: %w[A-v0 A-v1 A-v2 A-v3], registry: @registry
      )
    end
  end

  test :candidate_must_belong_to_the_manifest_supplier do
    assert_raises(ArgumentError) do
      Reconciliation::Delivery::DeliveryManifest.new(
        manifest_id: "M-bad", supplier_id: ScenarioSupport::SUPPLIER_A,
        candidate_version_ids: %w[B-v1 A-v1 A-v2], registry: @registry
      )
    end
  end

  test :pages_stay_queryable_when_no_common_approved_version do
    manifest = build_manifest
    manifest.add_page(page_id: "page-1", table: manifest_page_one_old)
    manifest.add_page(page_id: "page-2", table: manifest_page_two_new)

    decision = manifest.evaluate(decided_at: Time.utc(2026, 9, 1, 22, 0))

    page_one = decision.page_result("page-1")
    page_two = decision.page_result("page-2")

    assert(page_one.individually_deliverable?)
    assert(page_two.individually_deliverable?)
    assert_equal(%w[A-v1], page_one.allowed_version_ids)
    assert_equal(%w[A-v2], page_two.allowed_version_ids)
    assert_equal([], page_one.allowed_version_ids & page_two.allowed_version_ids)
    assert(!decision.published?)
    refute_nil(decision.reason)
    assert_equal([], decision.partitions)

    check = page_one.column_checks.find { |item| item[:header_coordinate] == "A1" }
    assert_equal('"Qty"', check[:raw_heading])
    assert_equal("qty", check[:display_heading])
    assert_equal(:approved, check[:versions]["A-v1"])
    assert_equal(:blocked_not_effective, check[:versions]["A-v2"])
  end

  test :publish_is_refused_for_the_whole_batch_without_common_version do
    manifest = build_manifest
    manifest.add_page(page_id: "page-1", table: manifest_page_one_old)
    manifest.add_page(page_id: "page-2", table: manifest_page_two_new)

    decision = manifest.publish(decided_at: Time.utc(2026, 9, 1, 22, 5))
    assert(!decision.published?)
    assert_nil(decision.selected_version_id)
    assert_equal(0, manifest.decision_history.size)
  end

  test :cannot_pick_a_version_that_only_fits_one_page do
    manifest = build_manifest
    manifest.add_page(page_id: "page-1", table: manifest_page_one_old)
    manifest.add_page(page_id: "page-2", table: manifest_page_two_new)

    assert_raises(ArgumentError) do
      manifest.publish_with("A-v1", decided_at: Time.utc(2026, 9, 1, 22, 10))
    end
  end

  test :amendment_changes_only_page_one_and_keeps_page_two_partition do
    night = Time.utc(2026, 9, 1, 22, 0)
    morning = Time.utc(2026, 9, 2, 8, 0)
    manifest = build_manifest
    manifest.add_page(page_id: "page-1", table: manifest_page_one_old)
    manifest.add_page(page_id: "page-2", table: manifest_page_two_new)

    refused = manifest.evaluate(decided_at: night)
    manifest.record(refused)
    assert(!refused.published?)

    assert_raises(ArgumentError) do
      manifest.publish_with("A-v1", decided_at: night)
    end

    amended = manifest.amend(
      previous_decision_id: refused.decision_id,
      changed_pages: { "page-1" => amendable_page_one },
      version_id: "A-v3",
      decided_at: morning
    )

    assert(amended.published?)
    assert_equal("A-v3", amended.selected_version_id)
    assert_equal(refused.decision_id, amended.amends_decision_id)
    assert_equal(2, manifest.decision_history.size)
    assert_equal("M-1@2026-09-01T22:00:00Z", refused.decision_id)
    assert_equal("M-1@2026-09-02T08:00:00Z:amended", amended.decision_id)

    page_one = amended.partition("page-1")
    page_two = amended.partition("page-2")

    assert_equal("A-v3", page_one.version_id)
    assert_equal("A-v2", page_two.version_id)
    assert_includes(page_one.coordinates, "A2")
    assert_includes(page_one.coordinates, "C2")
    assert_includes(page_two.coordinates, "A2")

    page_two_flow = page_two.flows.find { |flow| flow[:cell_coordinate] == "A2" }
    assert_equal(ScenarioSupport::SUPPLIER_A, page_two_flow[:supplier_id])
    assert_equal(:gross_quantity, page_two_flow[:concept])
    assert_equal("40", page_two_flow[:value])
    assert(page_two.sealed?)

    old_page_two = manifest.decision_history.first.page_result("page-2")
    assert_equal(%w[A-v2], old_page_two.allowed_version_ids)
  end

  test :publish_records_selected_version_flows_and_coordinates do
    page_two_a =
      Reconciliation::SourceTable.from_csv(
        table_id: "A-page-2a", supplier_id: ScenarioSupport::SUPPLIER_A,
        issue_date: "2026-09-01",
        csv_text: "Qty,Amount\n40,400\n"
      )
    page_two_b =
      Reconciliation::SourceTable.from_csv(
        table_id: "A-page-2b", supplier_id: ScenarioSupport::SUPPLIER_A,
        issue_date: "2026-09-01",
        csv_text: "Qty,Amount\n50,500\n"
      )

    manifest = build_manifest
    manifest.add_page(page_id: "page-a", table: page_two_a)
    manifest.add_page(page_id: "page-b", table: page_two_b)

    decision = manifest.publish(decided_at: Time.utc(2026, 9, 1, 21, 0))
    assert(decision.published?)
    assert_equal("A-v2", decision.selected_version_id)
    assert_equal(1, manifest.decision_history.size)

    summary = decision.summary
    page_summary = summary[:pages].find { |page| page[:page_id] == "page-b" }
    assert_equal("A-v2", page_summary[:version_id])
    assert_includes(page_summary[:coordinates], "A2")
    assert_includes(page_summary[:coordinates], "B2")
    assert_equal(2, page_summary[:flow_count])

    flow = decision.partition("page-b").flows.find do |item|
      item[:cell_coordinate] == "A2"
    end
    assert_equal(:gross_quantity, flow[:concept])
    assert_equal("50", flow[:value])
    assert_equal("A1", flow[:header_coordinate])
  end

  test :sealed_partition_rejects_same_named_column_from_another_supplier do
    partition =
      Reconciliation::Delivery::AccountingPartition.new(
        partition_id: "P-2", supplier_id: ScenarioSupport::SUPPLIER_A,
        manifest_id: "M-1", page_id: "page-2", version_id: "A-v2"
      )
    partition.admit(supplier_id: ScenarioSupport::SUPPLIER_A,
                    table_id: "A-page-2", cell_coordinate: "A2",
                    header_coordinate: "A1", raw_heading: "Qty",
                    display_heading: "qty", value: "40",
                    concept: :gross_quantity, issue_date: Date.new(2026, 9, 1))
    partition.seal(sealed_at: Time.utc(2026, 9, 1, 22, 0))

    assert_raises(Reconciliation::Delivery::AccountingPartition::SupplierMismatch) do
      partition.admit(supplier_id: ScenarioSupport::SUPPLIER_B,
                      table_id: "B-new", cell_coordinate: "A2",
                      header_coordinate: "A1", raw_heading: "Qty",
                      display_heading: "qty", value: "99",
                      concept: :gross_quantity, issue_date: Date.new(2026, 9, 1))
    end
    assert_raises(Reconciliation::Delivery::AccountingPartition::SealedPartitionError) do
      partition.admit(supplier_id: ScenarioSupport::SUPPLIER_A,
                      table_id: "A-page-2", cell_coordinate: "A3",
                      header_coordinate: "A1", raw_heading: "Qty",
                      display_heading: "qty", value: "41",
                      concept: :gross_quantity, issue_date: Date.new(2026, 9, 1))
    end
  end
end
