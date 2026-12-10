module DailyReport
  class Pipeline
    include Support

    DEFAULT_NOW = "2026-12-09T20:15:00+08:00"

    def initialize(data_dir: DEFAULT_DATA_DIR, output_dir: DEFAULT_OUTPUT_DIR, now: nil)
      @data_dir = data_dir
      @output_dir = output_dir
      @now = now || ENV["DAILY_REPORT_NOW"] || DEFAULT_NOW
    end

    attr_reader :output_dir, :now

    def run
      store_data = load_json(File.join(@data_dir, "store_profiles.json"))
      receipt_data = load_json(File.join(@data_dir, "receipts.json"))
      submission_data = load_json(File.join(@data_dir, "submission_list.json"))
      rename_data = load_json(File.join(@data_dir, "rename_orders.json"))
      order = rename_data["orders"].first

      FileUtils.mkdir_p(@output_dir)

      evidence = EvidenceStore.new(@output_dir)
      submission_data["items"].each { |item| evidence.ingest_request(item) }
      receipt_data["receipts"].each { |receipt| evidence.ingest_receipt(receipt) }

      resolver = Resolver.new(store_profiles: store_data, receipts: receipt_data)
      resolved_rows = []
      pending_rows = []
      submission_data["items"].each do |item|
        row = resolver.resolve(item, as_of: ReportBuilder::V1_BUILT_AT, evidence: evidence)
        if row["status"] == "resolved"
          resolved_rows << row
        else
          pending_rows << row
        end
      end

      sources = {
        "store_profiles" => "data/store_profiles.json",
        "submission_list" => "data/submission_list.json",
        "formal_receipts" => "data/receipts.json"
      }
      v1 = ReportBuilder.build_v1(resolved_rows, pending_rows, sources)

      archive_dir = File.join(@output_dir, "archive", "finance")
      FileUtils.mkdir_p(archive_dir)
      v1_relative = Invariants::V1_RELATIVE
      v1_path = File.join(@output_dir, v1_relative)
      freeze_snapshot(v1_path, v1)

      planner = ResendPlanner.new(store_profiles: store_data)
      package = planner.build_package(
        v1_report: v1,
        submission_data: submission_data,
        order: order,
        created_at: @now
      )
      resend_relative = Invariants::RESEND_RELATIVE
      write_json(File.join(@output_dir, resend_relative), package)
      File.write(File.join(@output_dir, "resend", "resend_notice_2026-12-08.md"),
                 ReportRender.resend_notice(package))

      v2 = ReportBuilder.build_v2(v1, order, store_data, @now)
      write_json(File.join(@output_dir, Invariants::V2_RELATIVE), v2)
      File.write(File.join(@output_dir, "reports", "daily_report_2026-12-08_v2.csv"),
                 "\uFEFF" + ReportRender.to_csv(v2))
      File.write(File.join(@output_dir, "reports", "daily_report_2026-12-08_v2.md"),
                 ReportRender.to_markdown(v2) + "\n")

      File.write(File.join(@output_dir, "reports", "daily_report_2026-12-08_v1_finance.csv"),
                 "\uFEFF" + ReportRender.to_csv(v1))
      File.write(File.join(@output_dir, "reports", "daily_report_2026-12-08_v1_finance.md"),
                 ReportRender.to_markdown(v1) + "\n")

      pending_file = ReportBuilder.build_pending_file(v2, @now)
      pending_relative = Invariants::PENDING_RELATIVE
      write_json(File.join(@output_dir, pending_relative), pending_file)
      pending_csv_report = { "rows" => [], "pending_rows" => pending_file["rows"] }
      File.write(File.join(@output_dir, "review", "pending_verification_2026-12-08.csv"),
                 "\uFEFF" + ReportRender.to_csv(pending_csv_report))
      File.write(File.join(@output_dir, "review", "pending_verification_2026-12-08.md"),
                 ReportRender.pending_markdown(pending_file) + "\n")

      evidence_manifest = evidence.write_manifest(@now)

      archive_manifest = {
        "schema" => "gsb.daily_report.archive_manifest/v1",
        "generated_at" => @now,
        "immutable_policy" => "已发送财务的日报快照只写一次；重开读取本文件，任何后续更名与重发均不回写。",
        "files" => [
          {
            "path" => v1_relative,
            "role" => "finance_sent_snapshot_v1",
            "report_id" => v1["report_id"],
            "sent_at" => v1["sent_at"],
            "sha256" => sha256_file(v1_path),
            "bytes" => File.size(v1_path)
          }
        ]
      }
      write_json(File.join(archive_dir, "archive_manifest.json"), archive_manifest)

      run_manifest = build_run_manifest(
        data_files: %w[store_profiles.json receipts.json submission_list.json rename_orders.json],
        artifacts: [
          v1_relative, Invariants::ARCHIVE_MANIFEST_RELATIVE, Invariants::EVIDENCE_MANIFEST_RELATIVE,
          Invariants::V2_RELATIVE, Invariants::RESEND_RELATIVE, pending_relative,
          "reports/daily_report_2026-12-08_v2.csv", "reports/daily_report_2026-12-08_v2.md",
          "reports/daily_report_2026-12-08_v1_finance.csv", "reports/daily_report_2026-12-08_v1_finance.md",
          "resend/resend_notice_2026-12-08.md",
          "review/pending_verification_2026-12-08.csv", "review/pending_verification_2026-12-08.md"
        ],
        v1: v1, v2: v2, package: package, evidence_manifest: evidence_manifest
      )
      write_json(File.join(@output_dir, "run_manifest.json"), run_manifest)

      checks = Invariants.verify_outputs!(@output_dir, data_dir: @data_dir)

      {
        v1: v1, v2: v2, resend: package, pending: pending_file,
        checks: checks, output_dir: @output_dir, now: @now
      }
    end

    private

    def freeze_snapshot(path, report)
      content = serialize_json(report)
      if File.exist?(path)
        if File.binread(path) != content.b
          raise ArchiveTampered, "财务快照已存在且内容与重建结果不一致，拒绝覆盖: #{path}"
        end
      else
        FileUtils.mkdir_p(File.dirname(path))
        File.binwrite(path, content)
      end
    end

    def build_run_manifest(data_files:, artifacts:, v1:, v2:, package:, evidence_manifest:)
      {
        "schema" => "gsb.daily_report.run_manifest/v1",
        "generated_at" => @now,
        "pipeline" => "DailyReport::Pipeline",
        "pipeline_version" => DailyReport::VERSION,
        "ruby_version" => RUBY_VERSION,
        "data_inputs" => data_files.map do |name|
          path = File.join(@data_dir, name)
          { "file" => "data/#{name}", "sha256" => sha256_file(path), "bytes" => File.size(path) }
        end,
        "artifacts" => artifacts.map do |relative|
          path = File.join(@output_dir, relative)
          {
            "path" => relative,
            "exists" => File.file?(path),
            "sha256" => File.file?(path) ? sha256_file(path) : nil,
            "bytes" => File.file?(path) ? File.size(path) : nil
          }
        end,
        "counts" => {
          "business_date" => ReportBuilder::BUSINESS_DATE,
          "v1_jia_old_id_rows" => v1["rows"].count { |row| row["store_id"] == Invariants::JIA_OLD_ID },
          "v1_yi_rows" => v1["rows"].count { |row| row["store_id"] == Invariants::YI_ID },
          "v1_pending_rows" => v1["pending_rows"].size,
          "v2_jia_new_id_rows" => v2["rows"].count { |row| row["store_id"] == Invariants::JIA_NEW_ID },
          "v2_jia_old_id_rows" => v2["rows"].count { |row| row["store_id"] == Invariants::JIA_OLD_ID },
          "v2_yi_rows" => v2["rows"].count { |row| row["store_id"] == Invariants::YI_ID },
          "v2_pending_rows" => v2["pending_rows"].size,
          "resend_corrections" => package["corrections"].size,
          "evidence_files" => evidence_manifest["file_count"]
        }
      }
    end
  end
end
