# frozen_string_literal: true

require_relative "spec_helper"

RSpec.describe "full-scale backfill diagnostic (60,000 件 / 200 条异常)" do
  before(:all) do
    @dir = Dir.mktmpdir("backfill-full")
    Backfill::Fixture.new(@dir).run
    @materials = Backfill::Fixture.load_materials(@dir)
    @expected = Backfill::Fixture.load_expected(@dir)
    @store = Backfill::Store.open(@dir)
    @diagnostic = Backfill::Diagnostic.new(store: @store, signed_materials: @materials,
                                           processor: Backfill::Processor.new).run
    @full = Backfill::FullReconciliation.new(data_log_path: File.join(@dir, "data.log"),
                                             signed_materials: @materials).run
  end

  after(:all) do
    FileUtils.rm_rf(@dir)
  end

  it "processes exactly 60,000 incoming items covering 59,950 signed registration numbers" do
    expect(@materials.size).to eq(59_950)
  end

  it "derives 正在生效 / 待核 / 需重新处理 scopes from the actual signed materials" do
    expect(@diagnostic.scopes[:effective].size).to eq(Backfill::Fixture::EXPECTED_EFFECTIVE)
    expect(@diagnostic.scopes[:pending].size).to eq(Backfill::Fixture::EXPECTED_PENDING)
    expect(@diagnostic.scopes[:reprocess].size).to eq(Backfill::Fixture::EXPECTED_REPROCESS)
  end

  it "matches the fixture's ground truth" do
    expect(@diagnostic.classification).to eq(@expected)
  end

  it "agrees with the fully independent full reconciliation" do
    expect(@diagnostic.classification).to eq(@full.classification)
  end

  it "verifies real persistence, rollback and the same-value trap" do
    details = @diagnostic.details
    traps = @diagnostic.scopes[:reprocess].select { |reg| details[reg][:same_value_trap] }
    expect(traps.size).to eq(Backfill::Fixture::TRAP_ROLLBACK)
    traps.each do |reg|
      expect(details[reg][:reason]).to eq(:rolled_back)
      expect(details[reg][:receipt_was_issued]).to be(true)
    end
  end

  it "distinguishes receipt-not-yet-generated from happened-but-confirmation-lost" do
    details = @diagnostic.details
    never_stored = @diagnostic.scopes[:reprocess].count { |reg| details[reg][:reason] == :never_stored }
    confirmation_lost = @diagnostic.scopes[:pending].count { |reg| details[reg][:reason] == :confirmation_lost }
    expect(never_stored).to eq(Backfill::Fixture::NEVER_STORED)
    expect(confirmation_lost).to eq(Backfill::Fixture::CONFIRMATION_LOST)
    @diagnostic.scopes[:pending].each do |reg|
      expect(details[reg][:verified]).to be(true) # durable record fetched and checked
    end
  end

  it "recovers with at most one tenth of the full reconciliation's persistent reads" do
    diagnostic_reads = @store.stats.persistent_reads
    expect(diagnostic_reads).to be_positive
    expect(diagnostic_reads * 10).to be <= @full.reads
  end

  it "re-validates zero confirmed rows whose original is unchanged" do
    expect(@diagnostic.revalidated_confirmed_unchanged).to eq(0)
    expect(@diagnostic.revalidations).to eq(Backfill::Fixture::STALE_WINS)
  end
end
