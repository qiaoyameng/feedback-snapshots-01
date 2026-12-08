# frozen_string_literal: true

RSpec.describe Commission::Schemas, "真实 Dry::Schema 检验" do
  it "两种格式都装载了真正的 Dry::Schema 处理器" do
    expect(Commission::Schemas::JSON_SCHEMA).to be_a(Dry::Schema::Processor)
    expect(Commission::Schemas::COUNTER_SCHEMA).to be_a(Dry::Schema::Processor)
    expect(Commission::Schemas.for(Commission::FORMAT_JSON)).to eq(Commission::Schemas::JSON_SCHEMA)
    expect(Commission::Schemas.for(Commission::FORMAT_COUNTER)).to eq(Commission::Schemas::COUNTER_SCHEMA)
  end

  shared_examples "同一条局部错误路径的四种成因" do |format, segment|
    let(:grid) { format == Commission::FORMAT_JSON ? json_grid : cf_grid }
    let(:revision) { Commission::OrderRevision.initial }
    let(:view) { Commission::DisplayView.new(grid, revision: revision, filter: Commission::PreFilter.new) }
    let(:outcome) { view.validate(format) }

    it "空字符串与缺键在同一字段路径上被 Dry 区分成 filled? 与 key?" do
      blank = outcome.receipts.find { |r| r.uid == "GA/A-03" }
      missing = outcome.receipts.find { |r| r.uid == "GA/A-04" }

      expect(blank.kind).to eq("registered_blank")
      expect(blank.predicate).to eq("filled?")
      expect(blank.raw_path).to eq([:groups, 0, segment, 2, :verdict])

      expect(missing.kind).to eq("missing")
      expect(missing.predicate).to eq("key?")
      expect(missing.raw_path).to eq([:groups, 0, segment, 3, :verdict])
    end

    it "类型错误落在 torque 局部路径" do
      type_error = outcome.receipts.find { |r| r.uid == "GA/A-02" }
      expect(type_error.kind).to eq("type")
      expect(type_error.predicate).to eq("float?")
      expect(type_error.raw_path).to eq([:groups, 0, segment, 1, :torque])
    end

    it "枚举越界给出 inclusion 回执" do
      inclusion = outcome.receipts.find { |r| r.uid == "GA/A-07" }
      expect(inclusion.kind).to eq("inclusion")
      expect(inclusion.predicate).to eq("included_in?")
      expect(inclusion.raw_path).to eq([:groups, 0, segment, 6, :verdict])
    end

    it "前置筛掉的项不产生任何回执" do
      uids = outcome.receipt_uids
      expect(uids).not_to include("GA/A-08", "GB/B-06", "GC/C-06")
    end
  end

  let(:cf_grid) do
    Commission::CounterFormParser.parse_file(case_fixture_path("counter_form_62921.cf"))
  end
  let(:json_grid) do
    Commission::ProcessJsonParser.parse_file(case_fixture_path("process_sheet_62921.json"))
  end

  describe "旧柜台表单 -> Dry::Schema.define" do
    include_examples "同一条局部错误路径的四种成因", Commission::FORMAT_COUNTER, :slots
  end

  describe "JSON 工序表 -> Dry::Schema.JSON" do
    include_examples "同一条局部错误路径的四种成因", Commission::FORMAT_JSON, :processes
  end
end
