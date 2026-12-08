# frozen_string_literal: true

require_relative "spec_helper"

RSpec.describe Backfill::Store do
  around do |example|
    Dir.mktmpdir("backfill-store") { |dir| @dir = dir; example.run }
  end

  def record(reg, vocab: "V1", doc: "D1")
    {reg: reg, sense: "s-#{reg}", vocab: vocab, retracted: false,
     origin: {doc_id: doc, signed_at: 1, signature: "sig-#{doc}"}}
  end

  def commit_record(store, rec, with_receipt: true)
    ph = Backfill::Hashing.content_hash(rec)
    tx = store.begin_tx
    store.stage(tx, rec, ph)
    store.commit(tx)
    store.receipt(tx, rec[:reg], ph) if with_receipt
    [tx, ph]
  end

  it "persists committed records and receipts across reopen" do
    store = Backfill::Store.open(@dir)
    rec = record("R1")
    _tx, ph = commit_record(store, rec)
    store.close

    reopened = Backfill::Store.open(@dir)
    live = reopened.live_entry("R1")
    expect(live[:ph]).to eq(ph)
    expect(live[:rcp]).to be(true)
    expect(reopened.fetch_record("R1")[:pl]).to eq(rec)
  end

  it "never makes staged-but-uncommitted records live" do
    store = Backfill::Store.open(@dir)
    rec = record("R1")
    tx = store.begin_tx
    store.stage(tx, rec, Backfill::Hashing.content_hash(rec))
    store.abandon!

    reopened = Backfill::Store.open(@dir)
    expect(reopened.live_entry("R1")).to be_nil
  end

  it "rollback of a committed transaction removes the live record and remembers it" do
    store = Backfill::Store.open(@dir)
    rec = record("R1")
    tx, ph = commit_record(store, rec)
    store.rollback(tx, ["R1"])
    store.close

    reopened = Backfill::Store.open(@dir)
    expect(reopened.live_entry("R1")).to be_nil
    rolled = reopened.rolled_back_entry("R1")
    expect(rolled[:ph]).to eq(ph)
    expect(rolled[:rcp]).to be(true) # 回执曾生成
    expect(reopened.fetch_rolled_back("R1")[:pl]).to eq(rec)
  end

  it "keeps the newer live record when an older transaction is rolled back" do
    store = Backfill::Store.open(@dir)
    old, _ = commit_record(store, record("R1", doc: "OLD"))
    new_tx, new_ph = commit_record(store, record("R1", doc: "NEW"))
    store.rollback(old, ["R1"])

    live = store.live_entry("R1")
    expect(live[:tx]).to eq(new_tx)
    expect(live[:ph]).to eq(new_ph)
    expect(store.rolled_back_entry("R1")).to be_nil
  end

  it "discards a torn tail left by a crash mid-append" do
    store = Backfill::Store.open(@dir)
    rec = record("R1")
    ph = Backfill::Hashing.content_hash(rec)
    tx = store.begin_tx
    store.stage(tx, rec, ph)
    store.simulate_torn_write!(JSON.generate({t: "com", tx: tx})[0, 10])
    store.abandon!

    reopened = Backfill::Store.open(@dir)
    expect(reopened.live_entry("R1")).to be_nil

    # the log is writable again after truncation
    rec2 = record("R2")
    _tx2, ph2 = commit_record(reopened, rec2)
    reopened.close
    expect(Backfill::Store.open(@dir).live_entry("R2")[:ph]).to eq(ph2)
  end

  it "recovers from manifest plus journal tail with few persistent reads" do
    store = Backfill::Store.open(@dir, checkpoint_every: 5)
    8.times do |i|
      commit_record(store, record(format("R%02d", i)))
      store.maybe_checkpoint
    end
    store.close

    reopened = Backfill::Store.open(@dir)
    stats = reopened.stats
    expect(stats.manifest_reads).to eq(1)
    expect(stats.journal_reads).to be < 20 # tail only, not the whole log
    expect(reopened.live_entry("R07")).not_to be_nil
  end

  it "counts targeted record and receipt fetches as persistent reads" do
    store = Backfill::Store.open(@dir)
    commit_record(store, record("R1"))
    store.close

    reopened = Backfill::Store.open(@dir)
    before = reopened.stats.persistent_reads
    reopened.fetch_record("R1")
    reopened.fetch_receipt("R1")
    stats = reopened.stats
    expect(stats.persistent_reads - before).to eq(2)
    expect(stats.record_reads).to eq(1)
    expect(stats.receipt_reads).to eq(1)
  end
end
