# frozen_string_literal: true
require_relative "spec_helper"

Sequel.extension :site_business_day_windows

describe "site_business_day_windows extension" do
  before do
    @db = Sequel.mock(:fetch=>[])
    @db.extension :site_business_day_windows
    @db.add_site_business_day_rule(
      :site=>'A', :utc_offset=>'+10:00',
      :effective_at=>Time.utc(2026, 1, 1), :revision=>'a-1'
    )
    @db.add_site_business_day_rule(
      :site=>'A', :utc_offset=>'+08:00',
      :effective_at=>Time.utc(2026, 4, 2, 19), :revision=>'a-2'
    )
    @db.add_site_business_day_rule(
      :site=>'B', :utc_offset=>'+00:00',
      :effective_at=>Time.utc(2026, 1, 1), :revision=>'b-1'
    )
  end

  def window(site, date)
    @db.site_business_day_window(:site=>site, :business_date=>date)
  end

  it "keeps the real disjoint UTC union for A's 2026-04-03 business day" do
    w = window('A', Date.new(2026, 4, 3))
    w.utc_ranges.must_equal [
      Time.utc(2026, 4, 2, 18)...Time.utc(2026, 4, 2, 19),
      Time.utc(2026, 4, 2, 20)...Time.utc(2026, 4, 3, 20)
    ]
    w.pending_ranges.must_equal []
    w.complete?.must_equal true
  end

  it "applies A's first and last actual samples at the respective boundaries" do
    w = window('A', Date.new(2026, 4, 3))
    w.classify(Time.utc(2026, 4, 2, 18)).must_equal :included
    w.classify(Time.utc(2026, 4, 2, 18, 59, 59)).must_equal :included
    w.classify(Time.utc(2026, 4, 2, 19)).must_equal :excluded
    w.classify(Time.utc(2026, 4, 2, 19, 59)).must_equal :excluded
    w.classify(Time.utc(2026, 4, 2, 20)).must_equal :included
    w.classify(Time.utc(2026, 4, 3, 19, 59, 59)).must_equal :included
    w.classify(Time.utc(2026, 4, 3, 20)).must_equal :excluded
  end

  it "uses the actual interval union instead of one earliest/latest UTC pair" do
    sql = @db.site_daily_report_sql(:site=>'A', :business_date=>Date.new(2026, 4, 3))
    sql.must_include "(occurred_at >= '2026-04-02 18:00:00.000000')"
    sql.must_include "(occurred_at < '2026-04-02 19:00:00.000000')"
    sql.must_include "(occurred_at >= '2026-04-02 20:00:00.000000')"
    sql.must_include "(occurred_at < '2026-04-03 20:00:00.000000')"
    sql.must_include " OR "
  end

  it "does not let B borrow A's windows" do
    window('B', Date.new(2026, 4, 3)).utc_ranges.must_equal [
      Time.utc(2026, 4, 3, 4)...Time.utc(2026, 4, 4, 4)
    ]
    window('B', Date.new(2026, 4, 3)).classify(Time.utc(2026, 4, 2, 18)).must_equal :excluded
  end

  it "attributes a late sample to the business day containing its UTC instant" do
    attribution = @db.site_event_attribution([
      {:site=>'A', :occurred_at=>Time.utc(2026, 4, 2, 18)},
      {:site=>'A', :occurred_at=>Time.utc(2026, 4, 2, 19)},
      {:site=>'A', :occurred_at=>Time.utc(2026, 4, 2, 20)},
      {:site=>'B', :occurred_at=>Time.utc(2026, 4, 3, 4)}
    ])
    attribution[0][:site_business_date].must_equal Date.new(2026, 4, 3)
    attribution[1][:site_business_date].must_equal Date.new(2026, 4, 2)
    attribution[2][:site_business_date].must_equal Date.new(2026, 4, 3)
    attribution[3][:site_business_date].must_equal Date.new(2026, 4, 3)
    window('A', Date.new(2026, 4, 2)).classify(Time.utc(2026, 4, 2, 19)).must_equal :included
    window('A', Date.new(2026, 4, 3)).classify(Time.utc(2026, 4, 2, 19)).must_equal :excluded
  end

  it "moves the 18:50 sample from the old 04-03 report back to 04-02 after the 18:45 correction" do
    sample = Time.utc(2026, 4, 2, 18, 50)
    old_04_02 = window('A', Date.new(2026, 4, 2))
    old_04_03 = window('A', Date.new(2026, 4, 3))
    old_04_02.classify(sample).must_equal :excluded
    old_04_03.classify(sample).must_equal :included

    @db.add_site_business_day_rule(
      :site=>'A', :utc_offset=>'+08:00',
      :effective_at=>Time.utc(2026, 4, 2, 18, 45), :revision=>'a-3'
    )
    new_04_02 = window('A', Date.new(2026, 4, 2))
    new_04_03 = window('A', Date.new(2026, 4, 3))
    new_04_02.classify(sample).must_equal :included
    new_04_03.classify(sample).must_equal :excluded
    new_04_02.utc_ranges.must_include(Time.utc(2026, 4, 2, 18, 45)...Time.utc(2026, 4, 2, 20))
    new_04_03.utc_ranges.must_equal [
      Time.utc(2026, 4, 2, 18)...Time.utc(2026, 4, 2, 18, 45),
      Time.utc(2026, 4, 2, 20)...Time.utc(2026, 4, 3, 20)
    ]
  end

  it "reports events with no verifiable rule as pending" do
    db = Sequel.mock(:fetch=>[])
    db.extension :site_business_day_windows
    db.add_site_business_day_rule(
      :site=>'A', :utc_offset=>'+00:00',
      :effective_at=>Time.utc(2026, 3, 1)
    )
    w = db.site_business_day_window(:site=>'A', :business_date=>Date.new(2026, 2, 28))
    w.candidate_range.must_equal [Time.utc(2026, 2, 28, 4), Time.utc(2026, 3, 1, 4)]
    w.utc_ranges.must_equal [Time.utc(2026, 3, 1, 0)...Time.utc(2026, 3, 1, 4)]
    w.pending_ranges.must_equal [Time.utc(2026, 2, 28, 4)...Time.utc(2026, 3, 1, 0)]
    w.has_pending?.must_equal true

    attribution = db.site_event_attribution([
      {:site=>'A', :occurred_at=>Time.utc(2026, 2, 28, 12)}
    ])
    attribution.first[:site_business_day_status].must_equal :pending
    attribution.first[:site_business_date].must_be_nil
  end

  it "keeps a raw UTC sampling entry point" do
    sql = @db.site_daily_raw_dataset(
      :site=>'A',
      :utc_from=>Time.utc(2026, 4, 2, 18),
      :utc_to=>Time.utc(2026, 4, 3, 20)
    ).sql
    sql.must_include "(site = 'A')"
    sql.must_include "(occurred_at >= '2026-04-02 18:00:00.000000')"
    sql.must_include "(occurred_at < '2026-04-03 20:00:00.000000')"
  end

  it "leaves events before the first known rule pending" do
    sql = @db.site_daily_pending_dataset(:site=>'A', :utc_to=>Time.utc(2026, 1, 1)).sql
    sql.must_include "(site = 'A')"
    sql.must_include "(occurred_at < '2026-01-01 00:00:00.000000')"

    @db.site_daily_pending_dataset(:site=>'unknown').sql.must_equal "SELECT * FROM events WHERE (site = 'unknown')"
  end

  it "can recompute from a saved window instead of the current rules" do
    saved = window('A', Date.new(2026, 4, 3))
    @db.add_site_business_day_rule(
      :site=>'A', :utc_offset=>'+08:00',
      :effective_at=>Time.utc(2026, 4, 2, 18, 45), :revision=>'a-3', :replaces=>'a-2'
    )
    recomputed = @db.site_daily_dataset(
      :site=>'A', :business_date=>Date.new(2026, 4, 3), :window=>saved
    ).sql
    recomputed.must_include "(occurred_at >= '2026-04-02 18:00:00.000000')"
    recomputed.must_include "(occurred_at < '2026-04-02 19:00:00.000000')"
    recomputed.must_include "(occurred_at >= '2026-04-02 20:00:00.000000')"
  end

  it "does not use a truthy false literal when there is no valid interval" do
    db = Sequel.mock(:fetch=>[])
    db.extension :site_business_day_windows
    sql = db.site_daily_dataset(:site=>'X', :business_date=>Date.new(2026, 4, 3)).sql
    sql.must_include "(1 = 0)"
    sql.must_include "(site = 'X')"
  end

  it "restricts incremental and late backfill reads by UTC but keeps the business-day union" do
    sql = @db.site_daily_incremental_dataset(
      :site=>'A', :business_date=>Date.new(2026, 4, 3),
      :utc_from=>Time.utc(2026, 4, 2, 18),
      :utc_to=>Time.utc(2026, 4, 2, 21)
    ).sql
    sql.must_include "(occurred_at >= '2026-04-02 18:00:00.000000')"
    sql.must_include "(occurred_at < '2026-04-02 19:00:00.000000')"
    sql.must_include "(occurred_at >= '2026-04-02 20:00:00.000000')"
    sql.must_include "(occurred_at >= '2026-04-02 18:00:00.000000')"
    sql.must_include "(occurred_at < '2026-04-02 21:00:00.000000')"
  end

  it "stores the actual SQL and the adopted rules in a signed report" do
    report = @db.site_daily_report(
      :site=>'A', :business_date=>Date.new(2026, 4, 3), :key=>'secret'
    )
    report.signed?.must_equal true
    report.verify('secret').must_equal true
    report.verify('wrong').must_equal false
    report.utc_ranges.must_equal window('A', Date.new(2026, 4, 3)).utc_ranges
    report.rule_segments.length.must_equal 2
    report.rules_used.map(&:offset_string).must_equal ['+10:00', '+08:00']
    report.sql.must_include "OR"
  end

  it "keeps the signed old report queryable under its original rules after a correction" do
    old = @db.publish_site_daily_report(
      :site=>'A', :business_date=>Date.new(2026, 4, 3), :key=>'secret'
    )
    old_ranges = old.utc_ranges
    @db.add_site_business_day_rule(
      :site=>'A', :utc_offset=>'+08:00',
      :effective_at=>Time.utc(2026, 4, 2, 18, 45), :revision=>'a-3'
    )
    published = @db.site_daily_report_history('A', Date.new(2026, 4, 3))
    published.length.must_equal 1
    published.first.utc_ranges.must_equal old_ranges
    published.first.verify('secret').must_equal true
    @db.site_daily_report_history('A', Date.new(2026, 4, 3)).first.utc_ranges.must_equal old_ranges
  end

  it "matches a fresh query with incremental, late, and correction replay in order" do
    db = Sequel.mock(:fetch=>[], :autoid=>1)
    db.extension :site_business_day_windows
    db.add_site_business_day_rule(
      :site=>'A', :utc_offset=>'+10:00',
      :effective_at=>Time.utc(2026, 1, 1), :revision=>'a-1'
    )
    db.add_site_business_day_rule(
      :site=>'A', :utc_offset=>'+08:00',
      :effective_at=>Time.utc(2026, 4, 2, 19), :revision=>'a-2'
    )

    operations = [
      {:type=>:rule, :utc_offset=>'+08:00', :effective_at=>Time.utc(2026, 4, 2, 18, 45), :revision=>'a-3'}
    ]
    generated_at = Time.utc(2026, 4, 3, 23)
    replay = db.replay_site_daily_report(
      :site=>'A', :business_date=>Date.new(2026, 4, 3),
      :key=>'secret', :generated_at=>generated_at, :operations=>operations
    ).last
    fresh = db.site_daily_report(
      :site=>'A', :business_date=>Date.new(2026, 4, 3),
      :key=>'secret', :generated_at=>generated_at
    )
    replay.utc_ranges.must_equal fresh.utc_ranges
    replay.rule_segments.map(&:to_h).must_equal fresh.rule_segments.map(&:to_h)
    replay.sql.must_equal fresh.sql
    replay.signature.must_equal fresh.signature
  end
end
