# frozen_string_literal: true

require "tmpdir"
require "fileutils"
require "json"
require "bigdecimal"

require "dry/schema/inventory"

RSpec.describe Dry::Schema::Inventory::Engine do
  let(:root) { Dir.mktmpdir("inventory") }
  let(:engine) { described_class.new(root, via: :params) }

  after { FileUtils.rm_rf(root) }

  def baseline(engine = self.engine, kg_per_carton: 10)
    engine.open_baseline({
      spec_id: "BASE", reviewed_at: "2026-01-01",
      entries: [{sku: "S1", kg_per_carton: kg_per_carton}, {sku: "S2", kg_per_carton: 20}]
    })
  end

  def delivery(document_id:, date:, items:, form: "legacy_counter")
    {document_id: document_id, form: form, business_date: date, items: items}
  end

  def item(item_id, qty:, unit: :__absent__, sku: "S1")
    hash = {item_id: item_id, sku: sku, qty: qty}
    hash[:unit] = unit unless unit == :__absent__
    hash
  end

  def quantity(revision_id, targets, issued_at: "2026-09-30")
    {revision_id: revision_id, type: "quantity_correction", issued_at: issued_at, targets: targets}
  end

  def erratum(revision_id, dates:, entries:, spec_id: "ERR", issued_at: "2026-09-30")
    {
      revision_id: revision_id,
      type: "carton_spec_erratum",
      issued_at: issued_at,
      spec_id: spec_id,
      effective_dates: dates,
      entries: entries
    }
  end

  describe "keyword intake" do
    it "accepts inputs supplied as keyword fields" do
      baseline

      engine.deliver(
        document_id: "KW-1",
        form: "legacy_counter",
        business_date: "2026-08-01",
        items: [{item_id: "KW", sku: "S1", qty: 2}]
      )

      expect(engine.item("KW").kg).to eq("20")
    end
  end

  describe "unit defaults by form" do
    before { baseline }

    it "treats a missing unit on the old counter form as whole cartons" do
      engine.deliver(delivery(
        document_id: "OLD-1", date: "2026-08-01",
        items: [item("A", qty: 3)]
      ))

      audited = engine.audit_item("A")
      expect(audited.original["mode"]).to eq("carton")
      expect(audited.original["kg"]).to eq("30")
      expect(audited.original["form"]).to eq("legacy_counter")
    end

    it "treats a missing unit on the new form as kilograms" do
      engine.deliver(delivery(
        document_id: "NEW-1", date: "2026-08-01", form: "new_form",
        items: [item("B", qty: 7)]
      ))

      audited = engine.audit_item("B")
      expect(audited.original["mode"]).to eq("kg")
      expect(audited.original["kg"]).to eq("7")
    end

    it "leaves an explicitly blank unit pending for review" do
      engine.deliver(delivery(
        document_id: "BLANK-1", date: "2026-08-01",
        items: [item("C", qty: 4, unit: "")]
      ))

      audited = engine.audit_item("C")
      expect(audited.current["status"]).to eq("pending")
      expect(audited.current["kg"]).to be_nil
      expect(engine.pending_item_ids).to eq(["C"])
    end

    it "keeps explicit kilograms on the old form as kilograms" do
      engine.deliver(delivery(
        document_id: "KG-1", date: "2026-08-01",
        items: [item("D", qty: 5, unit: "kg")]
      ))

      expect(engine.audit_item("D").current["kg"]).to eq("5")
    end
  end

  describe "entry points" do
    before { baseline }

    it "produces the same canonical item from Params and JSON" do
      doc = delivery(
        document_id: "E-1", date: "2026-08-01",
        items: [item("E", qty: 2), item("F", qty: 9, unit: "")]
      )
      engine.deliver(doc, via: :params)
      other = described_class.new(File.join(root, "other"), via: :json)
      other.open_baseline({
        spec_id: "BASE", reviewed_at: "2026-01-01",
        entries: [{sku: "S1", kg_per_carton: 10}, {sku: "S2", kg_per_carton: 20}]
      }, via: :json)
      other.deliver({
        document_id: "E-1", form: "legacy_counter", business_date: "2026-08-01",
        items: [{item_id: "E", sku: "S1", qty: 2}, {item_id: "F", sku: "S1", qty: 9, unit: ""}]
      }, via: :json)

      expect(other.audit_item("E").to_h).to eq(engine.audit_item("E").to_h)
      expect(other.audit_item("F").to_h).to eq(engine.audit_item("F").to_h)
    end

    it "rejects a unit it cannot normalise instead of guessing" do
      expect {
        engine.deliver(delivery(
          document_id: "BAD-1", date: "2026-08-01",
          items: [item("G", qty: 1, unit: "boxes-of-unknown")]
        ))
      }.to raise_error(Dry::Schema::Inventory::InvalidDocument)
    end

    it "rejects new content for a published business date but still accepts redelivery" do
      engine.deliver(delivery(document_id: "P-1", date: "2026-08-01", items: [item("H", qty: 1)]))
      engine.publish("2026-08-01")

      duplicate = engine.deliver(delivery(document_id: "P-1", date: "2026-08-01", items: [item("H", qty: 1)]))
      expect(duplicate.duplicate?).to be(true)

      expect {
        engine.deliver(delivery(document_id: "P-2", date: "2026-08-01", items: [item("I", qty: 1)]))
      }.to raise_error(Dry::Schema::Inventory::PublishedPeriodLocked)
    end
  end

  describe "revisions" do
    before do
      baseline
      engine.deliver(delivery(
        document_id: "D-OLD", date: "2026-08-01",
        items: [item("OLD", qty: 3), item("OLD-2", qty: 5, unit: "kg")]
      ))

      %w[2026-09-26 2026-09-27 2026-09-28 2026-10-01 2026-10-02].each do |date|
        engine.deliver(delivery(
          document_id: "D-#{date}", date: date,
          items: [item("I-#{date}", qty: 2), item("K-#{date}", qty: 2, unit: "kg")]
        ))
      end
    end

    it "applies quantity corrections in issued order and keeps the original as evidence" do
      engine.revise(quantity("Q-1", [{item_id: "OLD", corrected_qty: 4}]))
      engine.revise(quantity("Q-2", [{item_id: "OLD", corrected_qty: 6}]))

      audited = engine.audit_item("OLD")
      expect(audited.original["qty"]).to eq("3")
      expect(audited.current["qty"]).to eq("6")
      expect(audited.current["kg"]).to eq("60")
      expect(audited.corrections.map { |row| row.fetch("revision_id") }).to eq(["Q-1", "Q-2"])
    end

    it "recomputes a kilogram item that a quantity revision makes heavier" do
      engine.revise(quantity("Q-KG", [{item_id: "OLD-2", corrected_qty: 8}]))

      expect(engine.item("OLD-2").kg).to eq("8")
      expect(engine.differences.map { |row| row.fetch("item_id") }).to include("OLD-2")
    end

    it "keeps an erratum scoped to the dates it covers" do
      engine.revise(erratum(
        "E-1", dates: %w[2026-09-26 2026-09-27],
        entries: [{sku: "S1", kg_per_carton: 11.5}]
      ))

      expect(engine.item("I-2026-09-26").kg).to eq("23")
      expect(engine.item("I-2026-09-27").kg).to eq("23")
      expect(engine.item("I-2026-09-28").kg).to eq("20")
      expect(engine.item("I-2026-10-01").kg).to eq("20")
      expect(engine.item("OLD").kg).to eq("30")
      expect(engine.item("K-2026-09-26").kg).to eq("2")
    end

    it "rewrites an item directly when its original form can no longer be produced" do
      engine.revise(quantity("Q-DIRECT", [{
        item_id: "OLD-2", corrected_qty: 6, unit: "kg", direct: true
      }]))

      audited = engine.audit_item("OLD-2")
      expect(audited.direct_rewrite?).to be(true)
      expect(audited.current.fetch("qty")).to eq("6")
      expect(audited.current.fetch("unit")).to eq({"state" => "explicit", "value" => "kg"})
      expect(audited.historical).to include(
        a_hash_including("qty" => "5", "mode" => "kg", "kg" => "5", "reason" => "direct_correction")
      )
    end

    it "records quantity evidence for every recomputed item" do
      engine.revise(quantity("Q-OLD", [{item_id: "OLD", corrected_qty: 4}]))

      audited = engine.audit_item("OLD")
      expect(audited.original).to include(
        "qty" => "3",
        "form" => "legacy_counter",
        "kg" => "30"
      )
      expect(audited.original.fetch("spec")).to include("spec_id" => "BASE", "kg_per_carton" => "10")
      expect(audited.delta_kg).to eq("10")
    end
  end

  describe "redelivery and interleaving" do
    before do
      baseline
      engine.deliver(delivery(document_id: "R-1", date: "2026-08-01", items: [item("R-1", qty: 2)]))
    end

    it "returns duplicate for the same content and rejects reused ids with new content" do
      duplicate = engine.deliver(delivery(document_id: "R-1", date: "2026-08-01", items: [item("R-1", qty: 2)]))
      expect(duplicate.duplicate?).to be(true)

      expect {
        engine.deliver(delivery(document_id: "R-1", date: "2026-08-01", items: [item("R-1", qty: 3)]))
      }.to raise_error(Dry::Schema::Inventory::ConflictingDelivery)
    end

    it "ignores a repeated revision without double counting" do
      revision = quantity("Q-REPEAT", [{item_id: "R-1", corrected_qty: 6}])
      engine.revise(revision)
      expect(engine.revise(revision).duplicate?).to be(true)

      expect(engine.item("R-1").kg).to eq("60")
      expect(engine.audit_item("R-1").corrections.length).to eq(1)
    end

    it "applies spec and quantity revisions arriving in either order to the same end state" do
      q = quantity("Q-X", [{item_id: "R-1", corrected_qty: 4}], issued_at: "2026-09-30")
      e = erratum("E-X", dates: %w[2026-08-01], entries: [{sku: "S1", kg_per_carton: 12}], issued_at: "2026-09-30")

      engine.revise(q)
      engine.revise(e)
      left = engine.audit_item("R-1").to_h

      other_root = File.join(root, "swapped")
      other = described_class.new(other_root, via: :params)
      other.open_baseline({spec_id: "BASE", reviewed_at: "2026-01-01", entries: [{sku: "S1", kg_per_carton: 10}, {sku: "S2", kg_per_carton: 20}]})
      other.deliver(delivery(document_id: "R-1", date: "2026-08-01", items: [item("R-1", qty: 2)]))
      other.revise(e)
      other.revise(q)

      normalize = ->(hash) {
        hash.reject { |key, _| key == "corrections" }
          .merge("corrections_qty" => hash.fetch("corrections").map { |row| [row.fetch("revision_id"), row.fetch("corrected_qty")] })
      }
      expect(normalize.(other.audit_item("R-1").to_h)).to eq(normalize.(left))
    end
  end

  describe "out of order arrival" do
    before do
      baseline
      engine.deliver(delivery(document_id: "LATE-1", date: "2026-08-01", items: [item("LATE", qty: 2, unit: "kg")]))
    end

    it "queues a revision that targets an item not yet delivered and applies it later" do
      engine.revise(quantity("Q-LATE", [{item_id: "NOT-YET", corrected_qty: 9}]))
      expect(engine.item("NOT-YET")).to be_nil

      engine.deliver(delivery(document_id: "LATER", date: "2026-08-02", items: [item("NOT-YET", qty: 3)]))

      expect(engine.item("NOT-YET").kg).to eq("90")
      expect(engine.item("NOT-YET").qty).to eq("9")
      expect(engine.replay.projection.items.fetch("NOT-YET").fetch("current_kg")).to eq("90")
    end
  end

  describe "durability" do
    before do
      baseline
      engine.deliver(delivery(document_id: "S-1", date: "2026-08-01", items: [item("S-1", qty: 2), item("S-2", qty: 3, unit: "")]))
      engine.deliver(delivery(document_id: "S-2", date: "2026-08-02", items: [item("S-3", qty: 4)]))
      engine.revise(quantity("Q-1", [{item_id: "S-1", corrected_qty: 5}]))
      engine.revise(erratum("E-1", dates: %w[2026-08-01], entries: [{sku: "S1", kg_per_carton: 12}]))
    end

    it "rebuilds the same inventory and amounts from the journal" do
      live = engine.state
      differences = engine.differences
      engine.rebuild!

      expect(engine.state.fetch("item_ids")).to eq(live.fetch("item_ids"))
      expect(engine.totals).to eq(live.fetch("totals"))
      expect(engine.differences).to eq(differences)
      expect(engine.pending_item_ids).to eq(live.fetch("pending_item_ids"))
    end

    it "catches up after a crash between journal append and item persistence" do
      expected = engine.totals

      crash = described_class.new(root, via: :params)
      crash.fault = ->(point, _payload) { raise Dry::Schema::Inventory::SimulatedCrash if point == "deliver:after-journal" }
      expect {
        crash.deliver(delivery(document_id: "S-CRASH", date: "2026-08-03", items: [item("S-CRASH", qty: 1)]))
      }.to raise_error(Dry::Schema::Inventory::SimulatedCrash)

      restarted = described_class.new(root, via: :params)
      outcome = restarted.restart
      expect(outcome.applied_events).to eq(1)
      expect(restarted.state.fetch("item_ids")).to include("S-CRASH")
      expect(Dry::Schema::Inventory::Canon.decimal_string(
        Dry::Schema::Inventory::Canon.decimal(restarted.totals.fetch("kg")) -
        Dry::Schema::Inventory::Canon.decimal(expected.fetch("kg"))
      )).to eq("10")
    end

    it "does not let revisions rewrite an already published daily report" do
      engine.publish("2026-08-01")
      published = engine.published("2026-08-01")
      before = JSON.parse(File.read(File.join(root, "reports", "2026-08-01", "report.json")))

      expect(before.fetch("totals")).to eq(published.report.fetch("totals"))
      expect(engine.report_hash("2026-08-01")).to eq(published.report_hash)
    end

    it "leaks abandoned staging directories but never overwrites a published report" do
      engine.publish("2026-08-01")
      FileUtils.mkdir_p(File.join(root, "reports", ".staging-2026-08-01-test"))

      expect(engine.recover_publications).to include("reports/.staging-2026-08-01-test")
      expect(engine.published("2026-08-01")).not_to be_nil
    end

    it "leaves the previous report readable when publication is interrupted before the swap" do
      engine.publish("2026-08-01")
      before = engine.report_hash("2026-08-01")

      interrupted = described_class.new(root, via: :params)
      interrupted.fault = ->(point, _payload) { raise Dry::Schema::Inventory::SimulatedCrash if point == "publish:before-swap" }
      expect { interrupted.publish("2026-08-02") }.to raise_error(Dry::Schema::Inventory::SimulatedCrash)

      expect(interrupted.published?("2026-08-02")).to be(false)
      expect(interrupted.report_hash("2026-08-01")).to eq(before)
      expect(interrupted.recover_publications).to include(a_string_matching(".staging-2026-08-02"))
      interrupted.fault = nil
      expect(interrupted.publish("2026-08-02").report_hash).to be_a(String)
    end
  end
end
