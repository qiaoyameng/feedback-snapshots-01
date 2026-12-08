# frozen_string_literal: true

# 本规格直接锁定题目中的故障现象：
#   跨组补件连续改两次后，重新读原格式竟会多出一个已登记空格。
# 正确行为：更正按稳定坐标幂等应用；两种原格式的全量回写与增量补丁回写
# 重开后，已登记空格集合、未填槽集合、格位总数都与原签发预期逐项一致。
RSpec.describe "跨组补件连续两次的回写重开" do
  subject(:run) { load_case_scenario }

  let(:expected) { load_expected_case }
  let(:final) { expected["final_state"] }

  it "更正第一次生效、第二次幂等无变化" do
    run # 触发整条链路
    [run.cf_phase, run.json_phase].each do |phase|
      expect(phase.first_change.changed?).to be(true)
      expect(phase.first_change.uid).to eq("GB/B-07")
      expect(phase.first_change.before_presence).to eq("missing")
      expect(phase.first_change.after_presence).to eq("filled")

      expect(phase.second_change.changed?).to be(false)
      expect(phase.delta_second.empty?).to be(true)
    end
  end

  it "跨组链接保留来源坐标 GA/A-04（界面号 3）与目标格 GB/B-07（显示号 07）" do
    expect(run.correction.origin_uid).to eq("GA/A-04")
    expect(run.correction.target_uid).to eq("GB/B-07")

    [run.cf_phase, run.json_phase].each do |phase|
      slot = phase.full_reopened_grid.find_slot("GB/B-07")
      expect(slot.presence).to eq(:filled)
      expect(slot.verdict).to eq("ok")
      expect(slot.torque).to eq(4.4)
      expect(slot.supplement_of).to eq("GA/A-04")
      expect(slot.correction_id).to eq("CORR-62921-01")
    end
  end

  it "两种原格式全量回写重开后，已登记空格一个不多、未填槽一个不少" do
    [run.cf_phase, run.json_phase].each do |phase|
      reopened = phase.full_reopened_grid

      expect(reopened.slot_count).to eq(24)
      expect(reopened.registered_blank_uids).to eq(final["registered_blank_uids"])
      expect(reopened.missing_uids).to eq(final["missing_uids"])
      expect(reopened.registered_blank_uids.size).to eq(3)
      expect(reopened.missing_uids.size).to eq(4)
    end
  end

  it "增量补丁应用到原始格式并连续投递两次后，重开结果与全量回写逐项相同" do
    [run.cf_phase, run.json_phase].each do |phase|
      # 同一笔增量重复应用（“连续改两次”的补丁层语义）必须幂等。
      expect(phase.patched_twice_same_delta_source).to eq(phase.patched_once_source)
      expect(phase.patched_second_edit_source).to eq(phase.patched_once_source)

      expect(phase.patched_once_grid.issued_tree_h).to eq(phase.full_reopened_grid.issued_tree_h)
      expect(phase.patched_twice_grid.issued_tree_h).to eq(phase.full_reopened_grid.issued_tree_h)
      expect(phase.patched_second_edit_grid.issued_tree_h).to eq(phase.full_reopened_grid.issued_tree_h)

      expect(phase.patched_twice_grid.registered_blank_uids).to eq(final["registered_blank_uids"])
      expect(phase.patched_twice_grid.missing_uids).to eq(final["missing_uids"])
    end
  end

  it "两种格式的最终格位树彼此一致，且每个 uid 的状态都等于台账预期" do
    expect(run.cf_phase.full_reopened_grid.same_issued_grid?(run.json_phase.full_reopened_grid)).to be(true)

    [run.cf_phase.full_reopened_grid, run.json_phase.full_reopened_grid].each do |grid|
      states = normalized_slot_states(grid)
      expect(states.keys.sort).to eq(expected["final_slot_states"].keys.sort)
      states.each do |uid, actual|
        expect(actual).to eq(expected["final_slot_states"][uid])
      end
    end
  end

  it "回写产物确实落盘且可从磁盘重新打开" do
    out = File.join(RUN_DIR, "scenario-62921")
    expect(File.exist?(File.join(out, "counter_form_62921.rewritten.cf"))).to be(true)
    expect(File.exist?(File.join(out, "process_sheet_62921.rewritten.json"))).to be(true)
    expect(File.exist?(File.join(out, "counter_form_62921.patched-twice.cf"))).to be(true)
    expect(File.exist?(File.join(out, "process_sheet_62921.patched-twice.json"))).to be(true)

    cf = Commission::CounterFormParser.parse_file(File.join(out, "counter_form_62921.patched-twice.cf"))
    js = Commission::ProcessJsonParser.parse_file(File.join(out, "process_sheet_62921.patched-twice.json"))
    expect(cf.registered_blank_uids).to eq(final["registered_blank_uids"])
    expect(js.registered_blank_uids).to eq(final["registered_blank_uids"])
  end
end
