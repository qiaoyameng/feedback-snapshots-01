# frozen_string_literal: true

RSpec.describe Commission::ProcessJsonParser, "JSON 工序表（PROCESS_SHEET/1）" do
  let(:path) { case_fixture_path("process_sheet_62921.json") }
  let(:raw) { JSON.parse(File.read(path)) }
  let(:grid) { described_class.parse_file(path) }

  it "解析两层变长数组：4 个外层组，共 24 个内层工序槽" do
    expect(raw["groups"].size).to eq(4)
    expect(raw["groups"].map { |g| g["processes"].size }).to eq([8, 7, 6, 3])
    expect(grid.slot_count).to eq(24)
    expect(grid.form_id).to eq("JS-62921")
    expect(grid.kind).to eq(Commission::FORMAT_JSON)
  end

  it "稳定坐标跨组唯一，显示号重复不影响身份" do
    expect(grid.find_slot("GA/A-03").display_no).to eq("03")
    expect(grid.find_slot("GA/A-04").display_no).to eq("3")
    expect(grid.find_slot("GB/B-02").display_no).to eq("03")
    expect(grid.find_slot("GC/C-03").display_no).to eq("03")
    expect(grid.find_slot("GD/D-03").display_no).to eq("03")

    expect(grid.slots.count { |s| s.display_no == "03" }).to eq(4)
    expect(grid.slots.map(&:uid).uniq.size).to eq(24)
  end

  it "JSON 层面保留空字符串键与缺键的区别" do
    ga03 = raw["groups"][0]["processes"][2]
    ga04 = raw["groups"][0]["processes"][3]
    expect(ga03).to have_key("verdict")
    expect(ga03["verdict"]).to eq("")
    expect(ga04).not_to have_key("verdict")

    expect(grid.registered_blank_uids).to eq(%w[GA/A-03 GB/B-03 GC/C-03])
    expect(grid.missing_uids).to eq(%w[GA/A-04 GB/B-04 GB/B-07 GC/C-04 GD/D-02])
  end

  it "非法扭矩原文保留为字符串" do
    expect(grid.find_slot("GA/A-02").torque).to eq("BAD")
    expect(grid.find_slot("GB/B-01").torque).to eq(9.0)
  end

  it "与旧柜台表单描述同一份原签发格位" do
    cf_grid = Commission::CounterFormParser.parse_file(case_fixture_path("counter_form_62921.cf"))
    expect(grid.same_issued_grid?(cf_grid)).to be(true)
  end

  describe "回写重开" do
    it "pretty JSON 写出后再解析，格位树逐项一致且不产生多余空键" do
      rewritten_path = run_output_path("json_roundtrip.json")
      Commission::ProcessJsonWriter.write_file(rewritten_path, grid)
      reopened = described_class.parse_file(rewritten_path)

      expect(reopened.issued_tree_h).to eq(grid.issued_tree_h)
      expect(reopened.registered_blank_uids).to eq(grid.registered_blank_uids)
      expect(reopened.missing_uids).to eq(grid.missing_uids)

      rewritten_raw = JSON.parse(File.read(rewritten_path))
      ga03 = rewritten_raw["groups"][0]["processes"][2]
      ga04 = rewritten_raw["groups"][0]["processes"][3]
      expect(ga03["verdict"]).to eq("")
      expect(ga04).not_to have_key("verdict")
    end
  end
end
