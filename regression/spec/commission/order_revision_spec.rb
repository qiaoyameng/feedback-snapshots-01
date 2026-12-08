# frozen_string_literal: true

RSpec.describe Commission::OrderRevision, "只改变显示顺序的修订" do
  let(:expected) { load_expected_case }

  describe "62921 双格式" do
    let(:cf_grid) { Commission::CounterFormParser.parse_file(case_fixture_path("counter_form_62921.cf")) }
    let(:json_grid) { Commission::ProcessJsonParser.parse_file(case_fixture_path("process_sheet_62921.json")) }

    it "两轮重排确实改变了显示排列（否则覆盖是空转）" do
      r1 = Commission::DisplayView.new(cf_grid, revision: Commission::OrderRevision.round_one_reverse)
      r2 = Commission::DisplayView.new(cf_grid, revision: Commission::OrderRevision.round_two_lex)

      expect(r1.view_groups[0][:slots].map(&:uid)).to eq(
        %w[GA/A-07 GA/A-06 GA/A-05 GA/A-04 GA/A-03 GA/A-02 GA/A-01]
      )
      expect(r2.group_uid_order).to eq(%w[GD GC GB GA])
      # 字典序下 "3" 排在所有 "0x" 之后：显示号陷阱被重排真实触发。
      expect(r2.view_groups[3][:slots].last.uid).to eq("GA/A-04")
    end

    it "重排不修改格位数据，三种空/缺状态与身份集合保持不变" do
      [cf_grid, json_grid].each do |grid|
        before = grid.issued_tree_h
        [
          Commission::OrderRevision.initial,
          Commission::OrderRevision.round_one_reverse,
          Commission::OrderRevision.round_two_lex
        ].each { |rev| Commission::DisplayView.new(grid, revision: rev) }
        expect(grid.issued_tree_h).to eq(before)
        expect(grid.registered_blank_uids).to eq(expected["initial_state"]["registered_blank_uids"])
        expect(grid.missing_uids).to eq(expected["initial_state"]["missing_uids"])
      end
    end

    it "同一批局部错误在三轮显示下解析出的 (uid, field, kind) 集合完全一致" do
      [cf_grid, json_grid].each do |grid|
        tuples_by_rev = [
          Commission::OrderRevision.initial,
          Commission::OrderRevision.round_one_reverse,
          Commission::OrderRevision.round_two_lex
        ].map do |rev|
          view = Commission::DisplayView.new(grid, revision: rev, filter: Commission::PreFilter.new)
          receipt_tuples(view.validate(grid.kind)).sort
        end

        expect(tuples_by_rev[1]).to eq(tuples_by_rev[0])
        expect(tuples_by_rev[2]).to eq(tuples_by_rev[0])
        expect(tuples_by_rev[0].size).to eq(11)
      end
    end
  end

  describe "一万工序夹具上的顺序修订" do
    let(:manifest) { load_generated_manifest }
    let(:grid) { Commission::CounterFormParser.parse_file(generated_fixture_path("grid_10000.cf")) }

    it "两轮重排后 690 条回执的坐标/字段/类别集合与签发序一致" do
      baseline = nil
      [
        Commission::OrderRevision.initial,
        Commission::OrderRevision.round_one_reverse,
        Commission::OrderRevision.round_two_lex
      ].each do |rev|
        view = Commission::DisplayView.new(grid, revision: rev, filter: Commission::PreFilter.new)
        tuples = receipt_tuples(view.validate(Commission::FORMAT_COUNTER)).sort
        baseline ||= tuples
        expect(tuples).to eq(baseline)
        expect(tuples.size).to eq(manifest["state_counts"]["expected_receipts"])
      end
    end
  end
end
