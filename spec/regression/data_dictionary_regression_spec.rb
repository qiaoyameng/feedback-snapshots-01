# frozen_string_literal: true

require_relative "../../regression/lib/ddr/harness"

# The same regression engine used by `regression/run.sh`, executed once per
# spec process.  Every named check becomes an RSpec example so the repository
# test suite and the terminal regression stay in lock-step.
REGRESSION_HARNESS = DDR::Harness.run

RSpec.describe "数据字典 Dry::Schema 嵌套规则一致性回归" do
  REGRESSION_HARNESS.report.checks.each do |check|
    it "[#{check.section}] #{check.name}" do
      expect(check.status).to eq(:passed), check.detail
    end
  end

  it "整套回归报告无失败、无错误" do
    report = REGRESSION_HARNESS.report
    expect(report.ok?).to be(true),
                          report.failures.map { |check| "#{check.full_name}: #{check.detail}" }.join("\n")
  end

  it "使用至少 500 个共享父定义、覆写各异的真实 Processor 入口" do
    metrics = REGRESSION_HARNESS.report.metrics
    expect(metrics[:scale_entries]).to be >= 500
    expect(metrics[:scale_groups]).to eq(target: 65, shadow: 65, untouched: 390)
  end

  it "局部刷新只重算依赖变更且规则行为变化的实例，编译耗时低于全量重建一半" do
    metrics = REGRESSION_HARNESS.report.metrics
    counts = metrics[:scale_refresh_counts]
    expect(counts).to eq(
      total: 520, dependent: 130, recompiled: 65, skipped_unchanged: 65, untouched: 390
    )
    expect(metrics[:scale_timing_ratio]).to be < 0.5
    expect(metrics[:scale_local_refresh_ms]).to be < metrics[:scale_full_rebuild_ms]
  end

  it "锁定缺少真实规则证据时无法还原的历史回执分类" do
    by_id = REGRESSION_HARNESS.report.metrics[:forensic_rows].to_h { |row| [row[:id], row[:status]] }
    expect(by_id["FR-01"]).to eq("verified")
    expect(by_id["FR-03"]).to eq("verified")
    expect(by_id["FR-04"]).to eq("unique")
    expect(by_id["FR-05"]).to eq("unique")
    expect(by_id["FR-06"]).to eq("unresolved")
    expect(by_id["FR-07"]).to eq("ambiguous")
    expect(by_id["FR-08"]).to eq("insufficient_evidence")
  end
end
