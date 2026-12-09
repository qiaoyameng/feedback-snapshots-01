# frozen_string_literal: true

require "tmpdir"
require "fileutils"

require "dry/schema/inventory"

# Integration coverage through the public Dry::Schema.Params and
# Dry::Schema.JSON entry points, mirroring the locale-style integration specs.
RSpec.describe "Inventory import through Params and JSON" do
  let(:root) { Dir.mktmpdir("inventory-integration") }

  after { FileUtils.rm_rf(root) }

  def engine(via, suffix)
    Dry::Schema::Inventory::Engine.new(File.join(root, suffix), via: via)
  end

  def baseline(engine)
    engine.open_baseline({
      spec_id: "BASE-2026",
      reviewed_at: "2026-01-01",
      entries: [{sku: "RICE", kg_per_carton: 10}, {sku: "FLOUR", kg_per_carton: 25}]
    })
  end

  def doc_via_params
    {
      document_id: "OLD-1",
      form: "legacy_counter",
      business_date: "2026-08-01",
      items: [
        {item_id: "OLD-1-A", sku: "RICE", qty: 4},
        {item_id: "OLD-1-B", sku: "FLOUR", qty: 2, unit: ""},
        {item_id: "OLD-1-C", sku: "RICE", qty: 7, unit: "kg"}
      ]
    }
  end

  def doc_via_json
    {
      "document_id" => "OLD-1",
      "form" => "legacy_counter",
      "business_date" => "2026-08-01",
      "items" => [
        {"item_id" => "OLD-1-A", "sku" => "RICE", "qty" => 4},
        {"item_id" => "OLD-1-B", "sku" => "FLOUR", "qty" => 2, "unit" => ""},
        {"item_id" => "OLD-1-C", "sku" => "RICE", "qty" => 7, "unit" => "kg"}
      ]
    }
  end

  it "accepts a legacy delivery through Params and JSON identically" do
    params_engine = engine(:params, "params")
    json_engine = engine(:json, "json")
    baseline(params_engine)
    baseline(json_engine)

    params_engine.deliver(doc_via_params)
    json_engine.deliver(doc_via_json)

    expect(params_engine.state.fetch("items")).to eq(json_engine.state.fetch("items"))
    expect(params_engine.state.fetch("totals")).to eq(json_engine.state.fetch("totals"))

    audited = params_engine.audit_item("OLD-1-A")
    expect(audited.original.fetch("mode")).to eq("carton")
    expect(audited.current.fetch("kg")).to eq("40")
  end

  it "accepts a September quantity revision delivered after the July batch through both entries" do
    params_engine = engine(:params, "params")
    json_engine = engine(:json, "json")
    [params_engine, json_engine].each { |instance| baseline(instance) }

    %w[2026-07-01 2026-07-02 2026-07-03].each_with_index do |date, index|
      params_engine.deliver({document_id: "JUL-#{index}", form: "new_form", business_date: date,
        items: [{item_id: "JUL-#{index}", sku: "RICE", qty: 3}]})
      json_engine.deliver({"document_id" => "JUL-#{index}", "form" => "new_form", "business_date" => date,
        "items" => [{"item_id" => "JUL-#{index}", "sku" => "RICE", "qty" => 3}]})
    end

    params_engine.revise({
      revision_id: "Q-SEP",
      type: "quantity_correction",
      issued_at: "2026-09-30",
      targets: [{item_id: "JUL-2", corrected_qty: 11}]
    })
    json_engine.revise({
      "revision_id" => "Q-SEP",
      "type" => "quantity_correction",
      "issued_at" => "2026-09-30",
      "targets" => [{"item_id" => "JUL-2", "corrected_qty" => 11}]
    })

    expect(params_engine.totals).to eq(json_engine.totals)
    expect(params_engine.differences).to eq(json_engine.differences)
  end

  it "shows an erratum covering a few September dates while later October stock keeps its weight" do
    params_engine = engine(:params, "params")
    json_engine = engine(:json, "json")
    [params_engine, json_engine].each { |instance| baseline(instance) }

    params_engine.deliver(doc_via_params)
    json_engine.deliver(doc_via_json)

    %w[2026-09-26 2026-09-27 2026-10-15].each_with_index do |date, index|
      params_engine.deliver({document_id: "SEP-#{index}", form: "legacy_counter", business_date: date,
        items: [{item_id: "SEP-#{index}", sku: "RICE", qty: 2}]})
      json_engine.deliver({"document_id" => "SEP-#{index}", "form" => "legacy_counter", "business_date" => date,
        "items" => [{"item_id" => "SEP-#{index}", "sku" => "RICE", "qty" => 2}]})
    end

    params_engine.revise({
      revision_id: "ERR-SEP",
      type: "carton_spec_erratum",
      issued_at: "2026-10-01",
      spec_id: "BASE-2026-CORR",
      effective_dates: %w[2026-09-26 2026-09-27],
      entries: [{sku: "RICE", kg_per_carton: 11.5}]
    })
    json_engine.revise({
      "revision_id" => "ERR-SEP",
      "type" => "carton_spec_erratum",
      "issued_at" => "2026-10-01",
      "spec_id" => "BASE-2026-CORR",
      "effective_dates" => %w[2026-09-26 2026-09-27],
      "entries" => [{"sku" => "RICE", "kg_per_carton" => 11.5}]
    })

    expect(params_engine.item("SEP-0").kg).to eq("23")
    expect(params_engine.item("SEP-1").kg).to eq("23")
    expect(params_engine.item("SEP-2").kg).to eq("20")
    expect(json_engine.item("SEP-2").kg).to eq("20")
  end
end
