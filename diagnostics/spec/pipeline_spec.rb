# frozen_string_literal: true

require_relative "spec_helper"

RSpec.describe Backfill::Pipeline do
  around do |example|
    Dir.mktmpdir("backfill-pipeline") { |dir| @dir = dir; example.run }
  end

  def item(reg, doc: "D1")
    {"reg" => reg, "sense" => "s-#{reg}", "vocab" => "V1", "retracted" => false,
     "origin" => {"doc_id" => doc, "signed_at" => "100", "signature" => "sig-#{doc}"}}
  end

  def boot(crashes)
    store = Backfill::Store.open(@dir)
    job_log = Backfill::JobLog.new(File.join(@dir, "job.log"))
    processor = Backfill::Processor.new
    pipeline = Backfill::Pipeline.new(processor: processor, store: store, job_log: job_log, crashes: crashes)
    [pipeline, store, job_log, processor]
  end

  it "uses the real Dry::Schema processor and rejects invalid items" do
    pipeline, _store, _log, processor = boot({})
    expect { pipeline.validate(item("R1").merge("reg" => "")) }.to raise_error(ArgumentError)
    expect(pipeline.validate(item("R1"))[:origin][:signed_at]).to eq(100) # coerced
    expect(processor.validation_count).to eq(2)
  end

  it "produces three look-alike SUCCESS markers with different durable truth" do
    crashes = {
      ["R-HOOK", "D1"] => :after_hook,
      ["R-STORE", "D1"] => :after_store,
      ["R-TORE", "D1"] => :during_commit
    }
    pipeline, store, job_log, = boot(crashes)

    %w[R-HOOK R-STORE R-TORE].each do |reg|
      record = pipeline.validate(item(reg))
      expect { pipeline.execute(record, worker: "A") }.to raise_error(Backfill::CrashError)
      store.abandon!
      store = Backfill::Store.open(@dir)
      pipeline = Backfill::Pipeline.new(processor: pipeline.processor, store: store,
                                        job_log: job_log, crashes: crashes)
    end

    # a clean one for contrast
    record = pipeline.validate(item("R-OK"))
    pipeline.execute(record, worker: "B")
    store.close
    job_log.close

    lines = File.readlines(File.join(@dir, "job.log")).map { |l| JSON.parse(l) }
    %w[R-HOOK R-STORE R-TORE R-OK].each do |reg|
      expect(lines.any? { |l| l["reg"] == reg && l["status"] == "SUCCESS" }).to be(true)
    end

    reopened = Backfill::Store.open(@dir)
    expect(reopened.live_entry("R-HOOK")).to be_nil          # 钩子跑完但存储未收到
    expect(reopened.live_entry("R-TORE")).to be_nil          # 提交记录被撕断
    expect(reopened.live_entry("R-STORE")).not_to be_nil     # 实收
    expect(reopened.live_entry("R-STORE")[:rcp]).to be(false) # 但确认回包丢失
    expect(reopened.live_entry("R-OK")[:rcp]).to be(true)
  end
end
