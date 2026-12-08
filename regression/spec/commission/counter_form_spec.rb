# frozen_string_literal: true

RSpec.describe Commission::CounterFormParser, "旧柜台表单（CFORM/1）" do
  let(:path) { case_fixture_path("counter_form_62921.cf") }
  let(:grid) { described_class.parse_file(path) }

  it "解析出 4 个组、24 个原签发格位" do
    expect(grid.groups.map(&:gid)).to eq(%w[GA GB GC GD])
    expect(grid.slot_count).to eq(24)
    expect(grid.form_id).to eq("CF-62921")
    expect(grid.kind).to eq(Commission::FORMAT_COUNTER)
  end

  it "用组坐标+格位 cell 作为稳定 uid，而不是显示号" do
    expect(grid.find_slot("GA/A-03").display_no).to eq("03")
    expect(grid.find_slot("GA/A-04").display_no).to eq("3")
    expect(grid.find_slot("GB/B-02").display_no).to eq("03")
    expect(grid.find_slot("GC/C-03").display_no).to eq("03")

    # 四个不同格位共用显示号 "03"，不得互相覆盖。
    expect(grid.slots.select { |s| s.display_no == "03" }.map(&:uid)).to eq(
      %w[GA/A-03 GB/B-02 GC/C-03 GD/D-03]
    )
    # "03" 与 "3" 是两个不同工序。
    expect(grid.slots.select { |s| s.display_no == "3" }.map(&:uid)).to eq(["GA/A-04"])
  end

  it "区分已登记空格（V= 空段）与原本没填的槽（无 V 段）" do
    expect(grid.registered_blank_uids).to eq(%w[GA/A-03 GB/B-03 GC/C-03])
    expect(grid.missing_uids).to eq(%w[GA/A-04 GB/B-04 GB/B-07 GC/C-04 GD/D-02])

    blank = grid.find_slot("GA/A-03")
    expect(blank.presence).to eq(:registered_blank)
    expect(blank.verdict_present).to be(true)
    expect(blank.verdict).to eq("")

    missing = grid.find_slot("GA/A-04")
    expect(missing.presence).to eq(:missing)
    expect(missing.verdict_present).to be(false)
    expect(missing.verdict).to be_nil
  end

  it "保留无法 coerce 的扭矩原文，交给 Dry 报类型错误" do
    bad = grid.find_slot("GA/A-02")
    expect(bad.torque).to eq("BAD")
    expect(bad.torque).to be_a(String)
    expect(grid.find_slot("GA/A-01").torque).to eq(120.0)
  end

  it "读出前置筛选项的状态" do
    filter = Commission::PreFilter.new
    expect(filter.rejected_uids(grid)).to eq(%w[GA/A-08 GB/B-06 GC/C-06])
    expect(grid.find_slot("GA/A-08").status).to eq("withdrawn")
    expect(grid.find_slot("GB/B-06").status).to eq("exempt")
  end

  describe "回写重开" do
    it "规范写出后再解析，逐格位保持一致且不新增已登记空格" do
      rewritten_path = run_output_path("counter_roundtrip.cf")
      Commission::CounterFormWriter.write_file(rewritten_path, grid)
      reopened = described_class.parse_file(rewritten_path)

      expect(reopened.issued_tree_h).to eq(grid.issued_tree_h)
      expect(reopened.registered_blank_uids).to eq(grid.registered_blank_uids)
      expect(reopened.missing_uids).to eq(grid.missing_uids)
      expect(reopened.slot_count).to eq(24)
    end

    it "文本编码层面保留 V= 空段与缺 V 段的区别" do
      text = Commission::CounterFormWriter.serialize(grid)
      ga03_line = text.lines.find { |line| line.start_with?("SLOT|GA|A-03|") }
      ga04_line = text.lines.find { |line| line.start_with?("SLOT|GA|A-04|") }

      expect(ga03_line).to include("V=")
      expect(ga03_line).to match(/V=\n?\z/)
      expect(ga04_line).not_to include("V")
    end
  end
end
