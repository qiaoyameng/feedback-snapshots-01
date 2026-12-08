# frozen_string_literal: true

RSpec.describe "万工序夹具（≥10,000 工序）" do
  let(:manifest) { load_generated_manifest }
  let(:filter) { Commission::PreFilter.new }

  def expected_tuples(manifest)
    manifest["expected_receipts"].map do |r|
      [r["uid"], r["field"], r["kind"], r["g_index"], r["s_index"]]
    end.sort
  end

  def actual_tuples(outcome)
    outcome.receipts.map do |r|
      [r.uid, r.field.to_s, r.kind, r.group_view_index, r.slot_view_index]
    end.sort
  end

  it "夹具规模与两层数组覆盖满足下限" do
    expect(manifest["slot_count"]).to be >= manifest["minimum_required"]
    expect(manifest["slot_count"]).to eq(10_080)
    expect(manifest["group_count"]).to eq(120)

    cf = Commission::CounterFormParser.parse_file(generated_fixture_path("grid_10000.cf"))
    js = Commission::ProcessJsonParser.parse_file(generated_fixture_path("sheet_10000.json"))
    expect(cf.slot_count).to be >= 10_000
    expect(js.slot_count).to be >= 10_000
    expect(cf.groups.map { |g| g.slots.size }.uniq).to eq([84])
  end

  it "包含与 62921 相同的局部错误路径，并制造大规模显示号重复陷阱" do
    cf = Commission::CounterFormParser.parse_file(generated_fixture_path("grid_10000.cf"))
    expect(cf.slots.count { |s| s.display_no == "03" }).to eq(120)
    expect(cf.slots.count { |s| s.display_no == "3" }).to eq(120)

    view = Commission::DisplayView.new(cf, revision: Commission::OrderRevision.initial, filter: filter)
    outcome = view.validate(Commission::FORMAT_COUNTER)

    manifest["archetype_example_uids"].each do |kind, uid|
      receipt = outcome.receipts.find { |r| r.uid == uid && r.kind == kind }
      raise "缺少 #{kind} 原型回执 #{uid}" if receipt.nil?

      expect(%w[verdict torque]).to include(receipt.field.to_s)
      expect(receipt.raw_path).to eq([:groups, receipt.group_view_index, :slots,
                                      receipt.slot_view_index, receipt.field])
    end
  end

  [
    ["grid_10000.cf", Commission::CounterFormParser, Commission::FORMAT_COUNTER, :slots],
    ["sheet_10000.json", Commission::ProcessJsonParser, Commission::FORMAT_JSON, :processes]
  ].each do |file, parser, format, segment|
    it "#{file}：真实 Dry 回执与独立台账 690 条逐项一致（坐标/类别/视图下标）" do
      grid = parser.parse_file(generated_fixture_path(file))
      view = Commission::DisplayView.new(grid, revision: Commission::OrderRevision.initial, filter: filter)
      outcome = view.validate(format)

      expect(outcome.receipts.size).to eq(manifest["state_counts"]["expected_receipts"])
      expect(actual_tuples(outcome)).to eq(expected_tuples(manifest))

      # 原始 Dry 路径段名必须与格式匹配，且路径下标经 Provenance 回到同一 uid。
      outcome.receipts.each do |receipt|
        expect(receipt.raw_path[2]).to eq(segment)
        resolved = view.provenance.resolve(receipt.raw_path)
        expect(resolved.uid).to eq(receipt.uid)
      end
    end

    it "#{file}：两轮不同重排后回执坐标集合不变（下标允许随显示顺序变化）" do
      grid = parser.parse_file(generated_fixture_path(file))
      baseline = nil

      coordinate_tuples = lambda do |outcome|
        outcome.receipts.map { |r| [r.uid, r.field.to_s, r.kind] }.sort
      end

      [
        Commission::OrderRevision.initial,
        Commission::OrderRevision.round_one_reverse,
        Commission::OrderRevision.round_two_lex
      ].each do |revision|
        view = Commission::DisplayView.new(grid, revision: revision, filter: filter)
        tuples = coordinate_tuples.call(view.validate(format))
        baseline ||= tuples
        expect(tuples).to eq(baseline)
        expect(tuples.size).to eq(manifest["state_counts"]["expected_receipts"])
      end
    end

    it "#{file}：万工序上的跨组更正连续两次后回写重开，不多一个已登记空格" do
      source = File.read(generated_fixture_path(file), encoding: "UTF-8")
      grid = parser.parse_file(generated_fixture_path(file))
      correction = Commission::Correction.from_manifest(manifest["correction"])
      target_uid = correction.target_uid

      before_blank = grid.registered_blank_uids.size
      before_missing = grid.missing_uids.size
      expect(grid.missing_uids).to include(target_uid)

      first = Commission::CorrectionApplier.apply(grid, correction)
      delta = Commission::PatchWriter.for_correction(grid, correction, format)
      second = Commission::CorrectionApplier.apply(grid, correction)
      expect(first.changed?).to be(true)
      expect(second.changed?).to be(false)

      patched = Commission::PatchApplier.apply(source, delta)
      patched_again = Commission::PatchApplier.apply(patched, delta)
      expect(patched_again).to eq(patched)

      full = format == Commission::FORMAT_COUNTER ? Commission::CounterFormWriter.serialize(grid) : Commission::ProcessJsonWriter.serialize(grid)
      rewritten_path = run_output_path("scale_rewritten.#{format == Commission::FORMAT_COUNTER ? 'cf' : 'json'}")
      File.write(rewritten_path, full, encoding: "UTF-8")
      reopened = parser.parse_file(rewritten_path)

      patched_path = run_output_path("scale_patched.#{format == Commission::FORMAT_COUNTER ? 'cf' : 'json'}")
      File.write(patched_path, patched, encoding: "UTF-8")
      patched_reopened = parser.parse_file(patched_path)

      expect(reopened.slot_count).to eq(10_080)
      expect(reopened.registered_blank_uids.size).to eq(before_blank)
      expect(reopened.missing_uids.size).to eq(before_missing - 1)
      expect(reopened.missing_uids).not_to include(target_uid)
      expect(reopened.registered_blank_uids).to eq(manifest["registered_blank_uids"])

      target = reopened.find_slot(target_uid)
      expect(target.presence).to eq(:filled)
      expect(target.verdict).to eq("ok")
      expect(target.supplement_of).to eq(correction.origin_uid)

      expect(patched_reopened.issued_tree_h).to eq(reopened.issued_tree_h)
    end
  end

  it "两种万工序格式的最终格位树一致，且整条大规模链路在预算时间内完成" do
    started = Process.clock_gettime(Process::CLOCK_MONOTONIC)

    cf = Commission::CounterFormParser.parse_file(generated_fixture_path("grid_10000.cf"))
    js = Commission::ProcessJsonParser.parse_file(generated_fixture_path("sheet_10000.json"))

    [cf, js].each do |grid|
      [
        Commission::OrderRevision.initial,
        Commission::OrderRevision.round_one_reverse,
        Commission::OrderRevision.round_two_lex
      ].each do |revision|
        view = Commission::DisplayView.new(grid, revision: revision, filter: filter)
        view.validate(grid.kind)
      end
      correction = Commission::Correction.from_manifest(manifest["correction"])
      Commission::CorrectionApplier.apply(grid, correction)
      Commission::CounterFormWriter.serialize(grid) if grid.kind == Commission::FORMAT_COUNTER
      Commission::ProcessJsonWriter.serialize(grid) if grid.kind == Commission::FORMAT_JSON
    end

    elapsed = Process.clock_gettime(Process::CLOCK_MONOTONIC) - started
    expect(cf.same_issued_grid?(js)).to be(true)
    expect(elapsed).to be < 20.0
    puts "\n[scale-10000] full two-format pipeline elapsed=#{elapsed.round(3)}s"
  end
end
