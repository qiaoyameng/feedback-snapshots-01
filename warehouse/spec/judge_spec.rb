# frozen_string_literal: true

require "dry/schema"

require_relative "../lib/warehouse"

RSpec.describe "warehouse ledger judgement" do
  describe "source semantics" do
    it "reads an old Params empty string as 待核 and a missing key as inherit" do
      empty = Warehouse::Events.gen1({
        "event_id" => "e1", "slot" => 1, "day" => "2026-11-05",
        "begin" => "10:00", "end" => "10:30", "state" => "",
        "source_seq" => 1, "revision" => 1
      }, received_seq: 1)
      missing = Warehouse::Events.gen1({
        "event_id" => "e2", "slot" => 1, "day" => "2026-11-05",
        "begin" => "10:00", "end" => "10:30",
        "source_seq" => 2, "revision" => 1
      }, received_seq: 2)

      expect(empty["status_intent"]).to eq("待核")
      expect(empty["evidence"]).to include("empty_string_filtered" => true)
      expect(missing["status_intent"]).to eq("inherit")
      expect(missing["evidence"]).to include("status_key_present" => false)
    end

    it "reads a new JSON explicit null as 停用 and a missing key as inherit" do
      null = Warehouse::Gen2Integration.gen2({
        "event_id" => "e3", "slot_id" => 1, "effective_date" => "2026-11-05",
        "window" => {"from" => "10:00", "to" => "10:30"},
        "status" => nil, "source_seq" => 3, "revision" => 1
      }, received_seq: 3)

      expect(null["status_intent"]).to eq("停用")
      expect(null["evidence"]).to include("explicit_null" => true)
    end

    it "rejects a JSON empty string instead of silently turning it into null" do
      expect {
        Warehouse::Gen2Integration.gen2({
          "event_id" => "e4", "slot_id" => 1, "effective_date" => "2026-11-05",
          "window" => {"from" => "10:00", "to" => "10:30"},
          "status" => "", "source_seq" => 4, "revision" => 1
        }, received_seq: 4)
      }.to raise_error(ArgumentError, /size cannot be less than 1/)
    end
  end

  describe "two blanks" do
    it "keeps trimmed blanks decidable and an evidence-less blank undecidable" do
      result = Warehouse::Judge.blank_case

      expect(result["same_bytes"]).to be(true)
      expect(result["distinguishable"]).to be(true)
      expect(result["trim_wait"]["verdict"][:verdict]).to eq("可判定")
      expect(result["trim_wait"]["verdict"][:meaning]).to eq("待核")
      expect(result["trim_stop"]["verdict"][:verdict]).to eq("可判定")
      expect(result["trim_stop"]["verdict"][:meaning]).to eq("停用")
      expect(result["lost_evidence"]["verdict"][:verdict]).to eq("不能判定")
    end
  end

  describe "late old event and report-only re-delivery" do
    it "does not let either change a signed gen2 status" do
      disk = Warehouse::Disk.new(Warehouse::Tmp.root("spec-history"))
      built = Warehouse::Scenario.build(disk)
      service = built[:service]

      gen2 = service.projection(Warehouse::GEN2, "2026-11-05", 101)
      expect(gen2["segments"].map { |segment| segment["status"] }).to eq(%w[启用 停用 启用])

      naive = service.naive_projection("2026-11-05", 101)
      expect(naive["segments"].map { |segment| segment["status"] }).to eq(%w[待核])
    end
  end

  describe "partial withdrawal" do
    it "only removes the withdrawn minutes" do
      disk = Warehouse::Disk.new(Warehouse::Tmp.root("spec-withdraw"))
      built = Warehouse::Scenario.build(disk)
      service = built[:service]

      projection = service.projection(Warehouse::GEN1, "2026-11-05", 100)
      segments = projection["segments"]
      expect(segments.map { |segment| [segment["from_label"], segment["to_label"], segment["status"]] })
        .to eq([["00:00", "10:15", "启用"], ["10:15", "10:30", "停用"], ["10:30", "24:00", "启用"]])
      expect(segments[1]["sources"].first).to include("event_id" => "g1-a")
    end
  end

  describe "interruptions" do
    it "shows only intent after the journal, bytes without a receipt after the report" do
      journal = Warehouse::Scenarios.issue_rows("issue/after-journal").first
      report = Warehouse::Scenarios.issue_rows("issue/after-report").first
      receipt = Warehouse::Scenarios.issue_rows("issue/after-receipt").first

      expect(journal["status"]["verdict"]).to eq("不能判定")
      expect(journal["status"]["report_present"]).to be(false)
      expect(journal["visible_complete"]).to eq([])

      expect(report["status"]["verdict"]).to eq("不能判定")
      expect(report["status"]["report_present"]).to be(true)
      expect(report["status"]["receipt_present"]).to be(false)

      expect(receipt["status"]["verdict"]).to eq("可判定")
      expect(receipt["visible_complete"]).to eq([receipt["report_id"]])
    end

    it "treats a summary without its receipt as undecidable" do
      before = Warehouse::Scenarios.summary_rows("summary/after-journal").first
      body = Warehouse::Scenarios.summary_rows("summary/after-summary").first
      done = Warehouse::Scenarios.summary_rows("summary/after-receipt").first

      expect(before["summary_present"]).to be(false)
      expect(before["verdict"]).to include("不能判定")
      expect(body["summary_present"]).to be(true)
      expect(body["receipt_present"]).to be(false)
      expect(body["verdict"]).to include("不能判定")
      expect(done["digest_match"]).to be(true)
      expect(done["verdict"]).to include("可判定")
    end

    it "requires both the withdrawal document and its receipt" do
      journal = Warehouse::Scenarios.withdrawal_rows("withdrawal/after-journal").first
      document = Warehouse::Scenarios.withdrawal_rows("withdrawal/after-document").first
      receipt = Warehouse::Scenarios.withdrawal_rows("withdrawal/after-receipt").first

      expect(journal["status"]["verdict"]).to eq("不能判定")
      expect(document["status"]["document_present"]).to be(true)
      expect(document["status"]["receipt_present"]).to be(false)
      expect(document["status"]["verdict"]).to eq("不能判定")
      expect(receipt["status"]["digest_match"]).to be(true)
      expect(receipt["status"]["verdict"]).to eq("可判定")
    end
  end

  describe "catalogue scale" do
    it "reads one shard for a same-day small-window change" do
      result = Warehouse::Scenarios.scale_case

      expect(result["slots"]).to eq(60_000)
      expect(result["days"]).to eq(30)
      expect(result["month_files"]).to eq(30)
      expect(result["files_written"]).to eq(1)
      expect(result["records_after"]).to eq(60_002)
      expect(result["kept_after"]).to eq(2)
      expect(result["rendered_after"]).to eq(
        [["00:00", "10:00", "启用"], ["10:00", "10:10", "待核"], ["10:10", "24:00", "启用"]]
      )
      expect(result["grid_before"]).to eq([["00:00", "24:00", "启用"]])
      expect(result["other_slots_rerendered"]).to eq(0)
      expect(result["read_ratio"]).to be < 10.0
      expect(result["below_one_tenth"]).to be(true)
    end
  end

  describe "archive recheck without the gen2 integration" do
    it "re-reads signed gen2 state and quantities from the archive alone" do
      disk = Warehouse::Disk.new(Warehouse::Tmp.root("spec-archive"))
      built = Warehouse::Scenario.build(disk)
      archive = Warehouse::Archive.export(disk, File.join(disk.root, "archive.json"))

      result = Warehouse::Archive.recheck(archive, built[:gen2_report][:report_id])
      expect(result["cells"].map { |cell| cell["verdict"] }).to all(eq("可判定"))
      expect(result["digest_match"]).to be(true)

      quantities = Warehouse::Archive.quantities(archive, built[:gen2_report][:report_id])
      expect(quantities["minutes_by_status"]).to eq("停用" => 60, "启用" => 2820)
      expect(quantities["verdict"]).to eq("可判定")
    end

    it "runs the offline recheck in a child process with no gen2 files" do
      script = File.join(__dir__, "..", "bin", "offline_recheck.rb")
      archive_path = File.join(Warehouse::Tmp.root("spec-offline"), "archive.json")
      disk = Warehouse::Disk.new(File.join(Warehouse::Tmp.base, "spec-offline-src"))
      built = Warehouse::Scenario.build(disk)
      Warehouse::Archive.export(disk, archive_path)

      sandbox = File.join(Warehouse::Tmp.root("spec-offline-lib"), "warehouse")
      FileUtils.mkdir_p(File.join(sandbox, "integration"))
      Dir[File.join(__dir__, "..", "lib", "warehouse", "*.rb")].each { |file| FileUtils.cp(file, sandbox) }
      FileUtils.cp(File.join(__dir__, "..", "lib", "warehouse", "integration.rb"), sandbox)

      output = `#{Gem.ruby} -I#{File.join(Warehouse::Tmp.base, "spec-offline-lib")} #{script} #{archive_path} #{built[:gen2_report][:report_id]}`
      parsed = JSON.parse(output)

      expect(parsed["gen2_integration_loaded"]).to be(false)
      expect(parsed["integration_files_present"]).to be(false)
      expect(parsed["archive_source"]).to include("spec-offline-lib")
      expect(parsed["verdict"]).to eq("可判定")
    end
  end
end
