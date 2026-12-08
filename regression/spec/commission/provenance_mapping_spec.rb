# frozen_string_literal: true

RSpec.describe Commission::Provenance, "视图下标 -> 原签发格位坐标" do
  let(:grid) do
    Commission::CounterFormParser.parse_file(case_fixture_path("counter_form_62921.cf"))
  end
  let(:filter) { Commission::PreFilter.new }

  def view_for(revision)
    Commission::DisplayView.new(grid, revision: revision, filter: filter)
  end

  describe "两轮不同重排后的路径还原" do
    it "第一轮组内逆序：GB 视图下标 0 是 B-07 而不是签发序的 B-01（相邻组错配防线）" do
      view = view_for(Commission::OrderRevision.round_one_reverse)
      resolution = view.provenance.resolve([:groups, 1, :slots, 0, :verdict])

      expect(resolution.gid).to eq("GB")
      expect(resolution.uid).to eq("GB/B-07")
      expect(resolution.slot.display_no).to eq("07")

      # 朴素“路径下标直接回指原签发数组”会错成 GB/B-01。
      expect(grid.groups[1].slots.first.uid).to eq("GB/B-01")
    end

    it "第二轮组逆序+显示号字典序：外层 3、内层 6 还原为显示号 3 的 GA/A-04" do
      view = view_for(Commission::OrderRevision.round_two_lex)
      resolution = view.provenance.resolve([:groups, 3, :slots, 6, :verdict])

      expect(view.group_uid_order).to eq(%w[GD GC GB GA])
      expect(resolution.uid).to eq("GA/A-04")
      expect(resolution.slot.display_no).to eq("3")

      # 同组的 "03"（GA/A-03）在字典序里位于下标 2，绝不与 "3" 混同。
      other = view.provenance.resolve([:groups, 3, :slots, 2, :verdict])
      expect(other.uid).to eq("GA/A-03")
      expect(other.slot.display_no).to eq("03")
    end

    it "跨组重复显示号 03 的三个回执各自回到不同坐标" do
      view = view_for(Commission::OrderRevision.round_two_lex)
      cases = [
        [[0, 2], "GD/D-03"], # GD 组的 03（无错误，仅验证台账）
        [[1, 2], "GC/C-03"],
        [[2, 1], "GB/B-02"], # GB 组显示 03 的是 B-02（其回执在 s=2 的是 B-03）
        [[3, 2], "GA/A-03"]
      ]
      cases.each do |(gi, si), uid|
        resolution = view.provenance.resolve([:groups, gi, :slots, si, :code])
        expect(resolution.uid).to eq(uid)
        expect(resolution.slot.display_no).to eq("03")
      end
    end

    it "path_for 与 resolve 互为逆操作，且被筛掉的坐标不在视图台账中" do
      view = view_for(Commission::OrderRevision.initial)
      path = view.provenance.path_for("GB/B-07", :verdict, Commission::FORMAT_COUNTER)
      expect(path).to eq([:groups, 1, :slots, 5, :verdict])
      expect(view.provenance.resolve(path).uid).to eq("GB/B-07")

      expect { view.provenance.path_for("GA/A-08", :verdict, Commission::FORMAT_COUNTER) }
        .to raise_error(Commission::ProvenanceError)
    end

    it "越界路径给出明确错误而不是静默错配" do
      view = view_for(Commission::OrderRevision.initial)
      expect { view.provenance.resolve([:groups, 9, :slots, 0, :verdict]) }
        .to raise_error(Commission::ProvenanceError)
      expect { view.provenance.resolve([:groups, 0, :slots, 99, :verdict]) }
        .to raise_error(Commission::ProvenanceError)
    end
  end

  describe "回执端到端坐标" do
    it "三个检查点的每条 Dry 错误都能解析到台账中的唯一签发格位" do
      [
        Commission::OrderRevision.initial,
        Commission::OrderRevision.round_one_reverse,
        Commission::OrderRevision.round_two_lex
      ].each do |revision|
        view = view_for(revision)
        outcome = view.validate(Commission::FORMAT_COUNTER)
        expect(outcome.receipts.size).to eq(11)

        outcome.receipts.each do |receipt|
          expect(receipt.uid).to match(/\A[A-Z]+\/[A-Z]-\d{2}\z/)
          expect(grid.slot?(receipt.uid)).to be(true)
          expect(receipt.gid).to eq(receipt.uid.split("/", 2).first)
        end

        # 重排只改变路径下标，不改变错误坐标集合。
        expect(receipt_tuples(outcome).map(&:first).sort).to eq(
          %w[
            GA/A-02 GA/A-03 GA/A-04 GA/A-07
            GB/B-03 GB/B-04 GB/B-07
            GC/C-02 GC/C-03 GC/C-04 GD/D-02
          ].sort
        )
      end
    end
  end
end
