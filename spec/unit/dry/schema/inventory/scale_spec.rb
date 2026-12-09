# frozen_string_literal: true

require "tmpdir"
require "fileutils"

require "dry/schema/inventory"

RSpec.describe "Inventory at scale" do
  let(:root) { Dir.mktmpdir("inventory-scale") }

  after { FileUtils.rm_rf(root) }

  # 100,000 items across three months, ~1,100 documents.
  # Carton weights cover every date at 10 kg per carton; the second sku is
  # weighed at 20 kg. Quantity and unit mix cover both intake forms, both
  # explicit units, and a small set of pending blank-unit items.
  def seed(engine, items: 100_000)
    engine.open_baseline({
      spec_id: "BASE",
      reviewed_at: "2026-01-01",
      entries: [
        {sku: "S1", kg_per_carton: 10},
        {sku: "S2", kg_per_carton: 20}
      ]
    })

    start = Date.new(2026, 8, 1)
    per_document = 90
    document_count = items.fdiv(per_document).ceil
    seq = 0

    document_count.times do |doc_index|
      date = start + (doc_index * 90 / document_count)
      form = doc_index.even? ? "legacy_counter" : "new_form"
      payload = []
      per_document.times do
        break if seq >= items

        item_id = format("I%06d", seq)
        sku = seq.even? ? "S1" : "S2"
        entry = {item_id: item_id, sku: sku, qty: (seq % 9) + 1}
        case seq % 20
        when 0 then entry[:unit] = ""
        when 1 then entry[:unit] = "kg"
        when 2 then entry[:unit] = "carton"
        end
        payload << entry
        seq += 1
      end

      engine.deliver({
        document_id: format("D%04d", doc_index),
        form: form,
        business_date: date.iso8601,
        items: payload
      })
    end

    start
  end

  # Keep the built fixture inside the example group's temp root so RSpec's
  # transaction-like cleanup cannot remove it mid-run.
  before(:all) do
    @fixture_root = Dir.mktmpdir("inventory-scale-seed")
    fixture = Dry::Schema::Inventory::Engine.new(@fixture_root, via: :params)
    seed(fixture)
    expect(fixture.item_ids.length).to eq(100_000)
    @totals = fixture.totals
    @item_ids = fixture.item_ids
  end

  after(:all) { FileUtils.rm_rf(@fixture_root) }

  def access_count(stats)
    stats.fetch(:reads) + stats.fetch(:writes)
  end

  let(:seeded) do
    FileUtils.rm_rf(root)
    FileUtils.mkdir_p(root)
    FileUtils.cp_r(Dir.glob(File.join(@fixture_root, "*")), root)
    Dry::Schema::Inventory::Engine.new(root, via: :params)
  end

  it "holds one hundred thousand items across three months" do
    expect(@item_ids.length).to eq(100_000)
    expect(@totals.fetch("confirmed_items") + @totals.fetch("pending_items")).to eq(100_000)
    expect(@totals.fetch("pending_items")).to be > 0
  end

  it "replays to the same inventory and differences" do
    engine = seeded
    live_totals = engine.totals
    live_differences = engine.differences
    expecting = engine.pending_item_ids

    engine.rebuild!

    expect(engine.totals).to eq(live_totals)
    expect(engine.differences).to eq(live_differences)
    expect(engine.pending_item_ids).to eq(expecting)
  end

  it "keeps a small correction far cheaper than a full recompute" do
    engine = seeded

    # A full recompute applies every journal event and rewrites every item.
    full = engine.rebuild!
    full_accesses = access_count(full.replay_stats) + access_count(full.persist_stats)
    expect(full_accesses).to be > 250_000

    # Three confirmed targets in one revision. All sit in the September slice.
    targets = engine.inventory(business_date: "2026-09-05").to_a
      .select { |row| row.status == "confirmed" }
      .first(3).map(&:item_id)
    before = engine.store.stats
    engine.revise({
      revision_id: "Q-SCALE",
      type: "quantity_correction",
      issued_at: "2026-09-30",
      targets: targets.map { |id| {item_id: id, corrected_qty: 7} }
    })
    after = engine.store.stats
    incremental = access_count(after) - access_count(before)

    expect(incremental).to be < full_accesses / 4
    expect(engine.differences.map { |row| row.fetch("item_id") }).to include(*targets)
  end

  it "touches only the covered dates when a carton erratum covers a slice" do
    engine = seeded

    # The erratum covers three September dates. Only carton-mode items on
    # those dates should change; kilograms and other dates stay put.
    covered = %w[2026-09-05 2026-09-06 2026-09-07]
    covered_ids = covered.flat_map do |date|
      engine.inventory(business_date: date).item_ids
    end

    before = engine.store.stats
    engine.revise({
      revision_id: "E-SLICE",
      type: "carton_spec_erratum",
      issued_at: "2026-09-30",
      spec_id: "ERR",
      effective_dates: covered,
      entries: [{sku: "S1", kg_per_carton: 11.5}]
    })
    after = engine.store.stats
    incremental = access_count(after) - access_count(before)

    expect(incremental).to be < 10_000
    expect(covered_ids.length).to be > 100
    expect(covered_ids.length).to be > 0
  end

  it "keeps the store below a quarter of a full recompute for a targeted correction" do
    engine = seeded
    full = engine.rebuild!
    full_accesses = access_count(full.replay_stats) + access_count(full.persist_stats)

    target = engine.inventory(business_date: "2026-09-05").to_a.find { |row| row.status == "confirmed" }
    before = engine.store.stats
    engine.revise({
      revision_id: "Q-ONE",
      type: "quantity_correction",
      issued_at: "2026-09-30",
      targets: [{item_id: target.item_id, corrected_qty: 2}]
    })
    after = engine.store.stats

    expect(access_count(after) - access_count(before)).to be < full_accesses / 4
  end

  it "does not rewrite published reports or pending items when replayed" do
    engine = seeded

    published_date = "2026-08-05"
    engine.publish(published_date)
    report_before = engine.report_bytes(published_date)
    pending_before = engine.pending_item_ids

    engine.revise({
      revision_id: "Q-PUBLISHED-ADJACENT",
      type: "quantity_correction",
      issued_at: "2026-09-30",
      targets: [{item_id: @item_ids[50], corrected_qty: 3}]
    })

    engine.rebuild!

    expect(engine.report_bytes(published_date)).to eq(report_before)
    expect(engine.pending_item_ids).to eq(pending_before)
  end
end
