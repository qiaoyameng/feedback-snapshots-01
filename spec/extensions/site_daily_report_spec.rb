# frozen_string_literal: true
require_relative "spec_helper"

describe "site_daily_report extension" do
  before do
    Sequel.extension(:site_daily_report)
    @report = Sequel::SiteDailyReport.new
    @day = "2026-12-08"
  end

  it "returns no view before the first legacy summary arrives" do
    @report.apply_detail(:site=>"A", :business_day=>@day, :revision=>7, :member=>"a", :amount=>6)

    @report.view(:site=>"A", :business_day=>@day).must_be_nil
  end

  it "keeps the usable legacy summary while the current revision is not fully matched" do
    @report.apply_summary(:site=>"A", :business_day=>@day, :revision=>7,
      :expected_members=>["a", "b"], :total=>10)
    @report.apply_detail(:site=>"A", :business_day=>@day, :revision=>7, :member=>"a", :amount=>6)

    view = @report.view(:site=>"A", :business_day=>@day)
    view.revision.must_equal 7
    view.basis.must_equal :summary
    view.total_amount.must_equal 10
    view.members.must_equal ["a", "b"]
    view.lines.must_equal({})
    view.wont_be :verified?
    view.available_members.must_equal ["a"]
    view.pending_members.must_equal ["b"]
  end

  it "ignores duplicate items and never mixes newer-revision items into the adopted one" do
    @report.apply_summary(:site=>"A", :business_day=>@day, :revision=>7,
      :expected_members=>["a", "b"], :total=>10)
    @report.apply_detail(:site=>"A", :business_day=>@day, :revision=>7, :member=>"a", :amount=>6)
    @report.apply_detail(:site=>"A", :business_day=>@day, :revision=>7, :member=>"a", :amount=>6)
    @report.apply_detail(:site=>"A", :business_day=>@day, :revision=>8, :member=>"b", :amount=>5)

    view = @report.view(:site=>"A", :business_day=>@day)
    view.revision.must_equal 7
    view.basis.must_equal :summary
    view.total_amount.must_equal 10
    view.lines.must_equal({})
    view.available_members.must_equal ["a"]
    view.pending_members.must_equal ["b"]
  end

  it "switches to item-by-item detail only after the same revision is complete" do
    @report.apply_summary(:site=>"A", :business_day=>@day, :revision=>7,
      :expected_members=>["a", "b"], :total=>10)
    @report.apply_detail(:site=>"A", :business_day=>@day, :revision=>7, :member=>"a", :amount=>6)
    @report.apply_detail(:site=>"A", :business_day=>@day, :revision=>8, :member=>"b", :amount=>5)
    @report.apply_detail(:site=>"A", :business_day=>@day, :revision=>7, :member=>"b", :amount=>4)

    view = @report.view(:site=>"A", :business_day=>@day)
    view.revision.must_equal 7
    view.basis.must_equal :detail
    view.total_amount.must_equal 10
    view.members.must_equal ["a", "b"]
    view.lines.must_equal({"a"=>6, "b"=>4})
    view.must_be :verified?
    view.available_members.must_equal ["a", "b"]
    view.pending_members.must_equal []
  end

  it "does not change the adopted basis when a late notice for the same revision arrives" do
    @report.apply_summary(:site=>"A", :business_day=>@day, :revision=>7,
      :expected_members=>["a", "b"], :total=>10)
    @report.apply_detail(:site=>"A", :business_day=>@day, :revision=>7, :member=>"a", :amount=>6)
    @report.apply_detail(:site=>"A", :business_day=>@day, :revision=>7, :member=>"b", :amount=>4)
    @report.apply_summary(:site=>"A", :business_day=>@day, :revision=>7,
      :expected_members=>["a", "b"], :total=>10)

    view = @report.view(:site=>"A", :business_day=>@day)
    view.revision.must_equal 7
    view.basis.must_equal :detail
    view.total_amount.must_equal 10
    view.lines.must_equal({"a"=>6, "b"=>4})
  end

  it "keeps the complete older revision while a newer revision is still missing members" do
    @report.apply_summary(:site=>"A", :business_day=>@day, :revision=>7,
      :expected_members=>["a", "b"], :total=>10)
    @report.apply_detail(:site=>"A", :business_day=>@day, :revision=>7, :member=>"a", :amount=>6)
    @report.apply_detail(:site=>"A", :business_day=>@day, :revision=>7, :member=>"b", :amount=>4)
    @report.apply_detail(:site=>"A", :business_day=>@day, :revision=>8, :member=>"b", :amount=>5)
    @report.apply_summary(:site=>"A", :business_day=>@day, :revision=>8,
      :expected_members=>["b", "c"], :total=>12)

    view = @report.view(:site=>"A", :business_day=>@day)
    view.revision.must_equal 7
    view.basis.must_equal :detail
    view.total_amount.must_equal 10
    view.lines.must_equal({"a"=>6, "b"=>4})
  end

  it "adopts the newer revision once its own roster is complete and reuses its existing items" do
    @report.apply_summary(:site=>"A", :business_day=>@day, :revision=>7,
      :expected_members=>["a", "b"], :total=>10)
    @report.apply_detail(:site=>"A", :business_day=>@day, :revision=>7, :member=>"a", :amount=>6)
    @report.apply_detail(:site=>"A", :business_day=>@day, :revision=>7, :member=>"b", :amount=>4)
    @report.apply_detail(:site=>"A", :business_day=>@day, :revision=>8, :member=>"b", :amount=>5)
    @report.apply_summary(:site=>"A", :business_day=>@day, :revision=>8,
      :expected_members=>["b", "c"], :total=>12)
    @report.apply_detail(:site=>"A", :business_day=>@day, :revision=>8, :member=>"c", :amount=>7)

    view = @report.view(:site=>"A", :business_day=>@day)
    view.revision.must_equal 8
    view.basis.must_equal :detail
    view.total_amount.must_equal 12
    view.members.must_equal ["b", "c"]
    view.lines.must_equal({"b"=>5, "c"=>7})
    view.must_be :verified?
  end

  it "never combines totals or lines across revisions while no revision is complete" do
    @report.apply_summary(:site=>"A", :business_day=>@day, :revision=>7,
      :expected_members=>["a", "b"], :total=>10)
    @report.apply_detail(:site=>"A", :business_day=>@day, :revision=>7, :member=>"a", :amount=>6)
    @report.apply_detail(:site=>"A", :business_day=>@day, :revision=>8, :member=>"b", :amount=>5)
    @report.apply_summary(:site=>"A", :business_day=>@day, :revision=>8,
      :expected_members=>["b", "c"], :total=>12)

    view = @report.view(:site=>"A", :business_day=>@day)
    view.revision.must_equal 7
    view.basis.must_equal :summary
    view.total_amount.must_equal 10
    view.lines.must_equal({})
    view.available_members.must_equal ["a"]
    view.pending_members.must_equal ["b"]
  end

  it "reconciles sites independently even when member numbers collide" do
    @report.apply_summary(:site=>"A", :business_day=>@day, :revision=>7,
      :expected_members=>["a", "b"], :total=>10)
    @report.apply_detail(:site=>"A", :business_day=>@day, :revision=>7, :member=>"a", :amount=>6)
    @report.apply_detail(:site=>"A", :business_day=>@day, :revision=>7, :member=>"b", :amount=>4)

    @report.apply_summary(:site=>"B", :business_day=>@day, :revision=>7,
      :expected_members=>["a", "b"], :total=>20)
    @report.apply_detail(:site=>"B", :business_day=>@day, :revision=>7, :member=>"a", :amount=>9)

    view_a = @report.view(:site=>"A", :business_day=>@day)
    view_b = @report.view(:site=>"B", :business_day=>@day)

    view_a.must_be :verified?
    view_a.revision.must_equal 7
    view_a.total_amount.must_equal 10
    view_a.lines.must_equal({"a"=>6, "b"=>4})

    view_b.wont_be :verified?
    view_b.basis.must_equal :summary
    view_b.total_amount.must_equal 20
    view_b.available_members.must_equal ["a"]
    view_b.pending_members.must_equal ["b"]
  end
end
