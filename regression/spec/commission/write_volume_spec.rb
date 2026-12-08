# frozen_string_literal: true

RSpec.describe "单笔更正写出量" do
  let(:manifest) { load_generated_manifest }
  let(:budget) { manifest["write_volume_budget"]["max_delta_to_full_ratio"] }
  let(:correction) { Commission::Correction.from_manifest(manifest["correction"]) }

  def measure(format, file, parser)
    grid = parser.parse_file(generated_fixture_path(file))
    first = Commission::CorrectionApplier.apply(grid, correction)
    delta = Commission::PatchWriter.for_correction(grid, correction, format)
    full =
      if format == Commission::FORMAT_COUNTER
        Commission::CounterFormWriter.serialize(grid)
      else
        Commission::ProcessJsonWriter.serialize(grid)
      end
    second = Commission::CorrectionApplier.apply(grid, correction)

    {
      format: format.to_s,
      target_uid: correction.target_uid,
      first_changed: first.changed?,
      second_changed: second.changed?,
      delta_bytes: delta.bytesize,
      full_bytes: full.bytesize,
      ratio: delta.bytesize.to_f / full.bytesize,
      delta_artifact: delta.artifact
    }
  end

  it "万工序旧柜台表单：单笔增量 < 完整回写的一成" do
    m = measure(Commission::FORMAT_COUNTER, "grid_10000.cf", Commission::CounterFormParser)
    expect(m[:first_changed]).to be(true)
    expect(m[:second_changed]).to be(false)
    expect(m[:ratio]).to be < budget
    expect(m[:delta_bytes]).to be < (m[:full_bytes] * budget)
    expect(m[:delta_artifact]).to include("TARGET|#{correction.target_uid}")
  end

  it "万工序 JSON 工序表：单笔增量 < 完整回写的一成" do
    m = measure(Commission::FORMAT_JSON, "sheet_10000.json", Commission::ProcessJsonParser)
    expect(m[:ratio]).to be < budget
    expect(m[:delta_bytes]).to be < (m[:full_bytes] * budget)
    ops = JSON.parse(m[:delta_artifact])
    expect(ops["target_uid"]).to eq(correction.target_uid)
    expect(ops["operations"].map { |op| op["uid"] }.uniq).to eq([correction.target_uid])
  end

  it "把实测写出量写入回归报告，供终端重跑后核对" do
    measurements = [
      measure(Commission::FORMAT_COUNTER, "grid_10000.cf", Commission::CounterFormParser),
      measure(Commission::FORMAT_JSON, "sheet_10000.json", Commission::ProcessJsonParser)
    ].map { |m| m.except(:delta_artifact) }

    report_path = File.join(RUN_DIR, "write_volume_report.json")
    File.write(report_path, JSON.pretty_generate(
      generated_at: Time.now.utc.iso8601,
      budget_ratio: budget,
      measurements: measurements
    ) + "\n")

    expect(File.exist?(report_path)).to be(true)
    measurements.each { |m| expect(m[:ratio]).to be < budget }
    summary = measurements.map do |m|
      "#{m[:format]} delta=#{m[:delta_bytes]}B full=#{m[:full_bytes]}B ratio=#{m[:ratio].round(5)}"
    end.join(" | ")
    puts "\n[write-volume] #{summary}"
  end
end
