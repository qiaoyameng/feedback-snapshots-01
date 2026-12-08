# frozen_string_literal: true

# 端到端集成：一份场景同时经历
#   两层变长数组（groups -> processes/slots）
#   前置筛掉 3 项（withdrawn/exempt）
#   两轮不同重排（组内逆序；组逆序+显示号字典序）
#   一次跨组更正（连续应用两次、增量+全量回写重开）
# 每份错误回执都与 expected_62921.json 的原签发格位预期逐项吻合
# （uid / 字段 / 错误类别 / 视图下标 / 原始 Dry 路径）。
RSpec.describe "62921 双格式端到端回归" do
  expected = JSON.parse(File.read(File.join(CASE_DIR, "expected_62921.json"), encoding: "UTF-8"))
  run = Commission::Scenario.new(
    case_dir: CASE_DIR,
    output_dir: File.join(RUN_DIR, "scenario-62921")
  ).run!

  format_runs = [
    {
      label: "旧柜台表单",
      format: Commission::FORMAT_COUNTER,
      checkpoints: run.cf_checkpoints,
      phase: run.cf_phase,
      grid: run.cf_grid,
      document_id: "CF-62921"
    },
    {
      label: "JSON 工序表",
      format: Commission::FORMAT_JSON,
      checkpoints: run.json_checkpoints,
      phase: run.json_phase,
      grid: run.json_grid,
      document_id: "JS-62921"
    }
  ]

  it "两份原格式各自的文档标识与格式标记正确" do
    expect(run.cf_grid.form_id).to eq(expected["documents"]["counter_form"]["document_id"])
    expect(run.json_grid.form_id).to eq(expected["documents"]["process_json"]["document_id"])
  end

  %w[rev-0-issued rev-1-reverse-slots rev-2-lex-display after-correction].each do |cp_key|
    format_runs.each do |fr|
      it "[#{fr[:label]}] 检查点 #{cp_key} 的每份回执与原签发格位预期逐项吻合" do
        cp = fr[:checkpoints].find { |c| c.revision.id == cp_key }
        expect(cp).not_to be_nil

        expected_sigs = expected_receipt_signatures(expected["checkpoints"][cp_key], fr[:format])
        actual_sigs = actual_receipt_signatures(cp.outcome)

        expect(actual_sigs).to eq(expected_sigs)
        expect(actual_sigs.size).to eq(expected["checkpoints"][cp_key]["receipts"].size)

        # 每条回执携带的组/显示号/工序码都必须能在原签发台账中按 uid 找回。
        cp.outcome.receipts.each do |receipt|
          slot = fr[:grid].find_slot(receipt.uid)
          expect(receipt.gid).to eq(slot.gid)
          expect(receipt.display_no).to eq(slot.display_no)
          expect(receipt.code).to eq(slot.code)
        end
      end
    end
  end

  it "两种格式在同一检查点解析出的坐标/类别/视图下标完全一致（仅路径段名不同）" do
    %w[rev-0-issued rev-1-reverse-slots rev-2-lex-display after-correction].each do |cp_key|
      cf_cp = run.cf_checkpoints.find { |c| c.revision.id == cp_key }
      js_cp = run.json_checkpoints.find { |c| c.revision.id == cp_key }

      project = lambda do |outcome|
        outcome.receipts.map do |r|
          [r.uid, r.field, r.kind, r.group_view_index, r.slot_view_index]
        end
      end

      expect(project.call(cf_cp.outcome)).to eq(project.call(js_cp.outcome))
    end
  end

  it "初始 11 条回执覆盖全部四种局部错误路径成因且不含被筛项" do
    initial = run.cf_checkpoints.first.outcome
    kinds = initial.receipts.group_by(&:kind).transform_values(&:size)
    expect(kinds).to eq(
      "type" => 1,
      "registered_blank" => 3,
      "missing" => 5,
      "inclusion" => 2
    )
    expect(initial.receipt_uids).not_to include(*expected["counts"]["filtered_out_uids"])
  end

  it "更正后回执从 11 条降为 10 条：GB/B-07 的 missing 被跨组补件消除" do
    after = run.cf_checkpoints.find { |c| c.revision.id == "after-correction" }.outcome
    expect(after.receipts.size).to eq(10)
    expect(after.receipt_uids).not_to include("GB/B-07")

    js_after = run.json_checkpoints.find { |c| c.revision.id == "after-correction" }.outcome
    expect(js_after.receipts.size).to eq(10)
    expect(js_after.receipt_uids).not_to include("GB/B-07")
  end

  it "整条链路的所有回写重开产物都与台账 final_slot_states 逐项吻合" do
    format_runs.each do |fr|
      [fr[:phase].full_reopened_grid, fr[:phase].patched_once_grid,
       fr[:phase].patched_twice_grid, fr[:phase].patched_second_edit_grid].each do |grid|
        states = normalized_slot_states(grid)
        expect(states).to eq(expected["final_slot_states"])
      end
    end
  end
end
