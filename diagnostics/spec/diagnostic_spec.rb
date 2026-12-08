# frozen_string_literal: true

require_relative "spec_helper"

RSpec.describe Backfill::Diagnostic do
  around do |example|
    Dir.mktmpdir("backfill-diag") { |dir| @dir = dir; example.run }
  end

  def record(reg, vocab: "V1", doc: "D1", retracted: false)
    {reg: reg, sense: "s-#{reg}", vocab: vocab, retracted: retracted,
     origin: {doc_id: doc, signed_at: 1, signature: "sig-#{doc}"}}
  end

  def commit(store, rec, receipt: true)
    ph = Backfill::Hashing.content_hash(rec)
    tx = store.begin_tx
    store.stage(tx, rec, ph)
    store.commit(tx)
    store.receipt(tx, rec[:reg], ph) if receipt
    [tx, ph]
  end

  def material_for(rec)
    {content_hash: Backfill::Hashing.content_hash(rec), vocab: rec[:vocab],
     retracted: rec[:retracted], doc_id: rec[:origin][:doc_id], signed_at: 1}
  end

  before do
    store = Backfill::Store.open(@dir)

    @rec_effective = record("R-EFF")
    commit(store, @rec_effective)

    @rec_pending = record("R-PEND")
    commit(store, @rec_pending, receipt: false) # 实收但确认回包丢失

    # R-GONE: 钩子跑完但存储未收到 — nothing written

    @rec_old = record("R-ROLL", vocab: "NORM-1", doc: "LEGACY")
    tx, = commit(store, @rec_old)
    store.rollback(tx, ["R-ROLL"]) # 实收后已被回滚

    @rec_stale = record("R-DUP", doc: "STALE")
    commit(store, @rec_stale) # 同号补发：库存里是非新签原件

    store.close

    @materials = {
      "R-EFF" => material_for(@rec_effective),
      "R-PEND" => material_for(@rec_pending),
      "R-GONE" => material_for(record("R-GONE")),
      # 重新规范后的词表碰巧与已回滚的旧事务同值
      "R-ROLL" => material_for(record("R-ROLL", vocab: "NORM-1", doc: "DOC-NEW")),
      "R-DUP" => material_for(record("R-DUP", doc: "DOC-NEW"))
    }
  end

  def run_diagnostic
    store = Backfill::Store.open(@dir)
    processor = Backfill::Processor.new
    diagnostic = Backfill::Diagnostic.new(store: store, signed_materials: @materials,
                                          processor: processor).run
    [diagnostic, store]
  end

  it "classifies the three look-alike success markers into distinct scopes" do
    diagnostic, = run_diagnostic
    expect(diagnostic.scopes[:effective]).to contain_exactly("R-EFF")
    expect(diagnostic.scopes[:pending]).to contain_exactly("R-PEND")
    expect(diagnostic.scopes[:reprocess]).to contain_exactly("R-GONE", "R-ROLL", "R-DUP")
  end

  it "distinguishes receipt-not-yet-generated from happened-but-confirmation-lost" do
    diagnostic, = run_diagnostic
    expect(diagnostic.details["R-GONE"][:reason]).to eq(:never_stored)
    expect(diagnostic.details["R-GONE"][:receipt_was_issued]).to be(false)
    expect(diagnostic.details["R-PEND"][:reason]).to eq(:confirmation_lost)
    expect(diagnostic.details["R-PEND"][:verified]).to be(true)
  end

  it "is not fooled by a rolled-back transaction with the same vocab value" do
    diagnostic, = run_diagnostic
    detail = diagnostic.details["R-ROLL"]
    expect(detail[:reason]).to eq(:rolled_back)
    expect(detail[:receipt_was_issued]).to be(true)
    expect(detail[:same_value_trap]).to be(true)
    expect(diagnostic.scopes[:effective]).not_to include("R-ROLL")
  end

  it "flags a stored row that is not the newly signed original" do
    diagnostic, = run_diagnostic
    detail = diagnostic.details["R-DUP"]
    expect(detail[:reason]).to eq(:origin_mismatch)
    expect(detail[:stored_doc]).to eq("STALE")
  end

  it "never re-validates confirmed rows whose original is unchanged" do
    diagnostic, = run_diagnostic
    expect(diagnostic.revalidated_confirmed_unchanged).to eq(0)
    expect(diagnostic.revalidations).to eq(1) # only the stale duplicate payload
  end

  it "agrees with the independent full reconciliation" do
    diagnostic, = run_diagnostic
    full = Backfill::FullReconciliation.new(
      data_log_path: File.join(@dir, "data.log"), signed_materials: @materials
    ).run
    expect(diagnostic.classification).to eq(full.classification)
  end
end
