# frozen_string_literal: true
#
# 区域报告双轨（运营预览 / 正式关账）—— Sequel 实际 SQL 核验
#
# 用本仓库的 Sequel 生成全部 SQL（mock 适配器，仅作 SQL 生成器），
# 再把生成的实际 SQL 交给 sqlite3 CLI 真实执行，逐步核对题述场景：
#   分站先行、区域按批准批切版、留待核、空分区按 0、重开后退版、已签报告按原版复核。
#
# 运行: ruby -Ilib region_reporting_check.rb

require 'sequel'
require 'json'
require 'open3'
require 'fileutils'

DB = Sequel.mock
# mock 默认把布尔字面量写成 't'/'f'，SQLite 会把非数值文本当 0 处理；
# 改成标准 TRUE/FALSE，使生成的 SQL 在 SQLite 上语义正确。
DB.extend_datasets(Module.new do
  def literal_true = 'TRUE'
  def literal_false = 'FALSE'
end)

SQLITE_DB = File.join(__dir__, 'region_reporting_check.sqlite3')
FileUtils.rm_f(SQLITE_DB)
$failures = 0

# 执行 Sequel 生成的实际 SQL，返回行（Hash 数组）
def run(sql, label = nil)
  puts "\n-- #{label}" if label
  puts sql
  out, err, stat = Open3.capture3('sqlite3', '-cmd', '.mode json', SQLITE_DB, sql)
  raise "sqlite3 执行失败: #{err}\n#{sql}" unless stat.success?
  rows = out.strip.empty? ? [] : JSON.parse(out, symbolize_names: true)
  puts "=> #{rows.inspect}" unless rows.empty?
  rows
end

def check(desc, actual, expected)
  ok = actual == expected
  $failures += 1 unless ok
  puts "#{ok ? 'PASS' : 'FAIL'}  #{desc}: 期望 #{expected.inspect} / 实际 #{actual.inspect}"
end

def ins(table, row) = run(DB[table].insert_sql(row))
def first_row(ds, label = nil) = run(ds.sql, label).first
def scalar(ds, label = nil) = first_row(ds, label)&.values&.first

# ---------------------------------------------------------------- 建表（DDL 也由 Sequel 生成）

DB.create_table(:preview_revisions) do      # 运营预览：每站每业务日独立修订（p1, p2, ...）
  primary_key :id
  String :station_id, null: false
  String :business_date, null: false
  String :revision, null: false
  Integer :boxes, null: false
  String :created_at, null: false
end
DB.create_table(:official_revisions) do     # 正式关账：每站每业务日独立修订（f1, f2, ...）
  primary_key :id
  String :station_id, null: false
  String :business_date, null: false
  String :revision, null: false
  Integer :boxes, null: false               # 已批准的空分区回执 boxes = 0
  String :preview_revision                  # 正式版注明采用的确切预览
  String :approval_batch, null: false       # 批准批号
  TrueClass :withdrawn, null: false, default: false
  String :created_at, null: false
end
DB.create_table(:approval_batches) do       # 批准批：全区域报告按同一批准批核一套站点数据
  String :id, primary_key: true
  String :region, null: false
  String :business_date, null: false
  String :status, null: false               # approved / reopened
  String :effective_at, null: false
end
DB.create_table(:approval_batch_requirements) do # 每张批准单指定站点须交的正式版；生效后固定
  primary_key :id
  String :batch_id, null: false
  String :station_id, null: false
  String :required_revision, null: false
end
DB.create_table(:region_reports) do
  primary_key :id
  String :region, null: false
  String :business_date, null: false
  String :batch_id, null: false             # 出具时实际采用的批准批
  String :issued_at, null: false
end
DB.create_table(:region_report_lines) do    # 出具时快照当次实际正式版，供日后按原版复核
  primary_key :id
  Integer :report_id, null: false
  String :station_id, null: false
  Integer :official_revision_id, null: false
  Integer :boxes, null: false
end
DB.sqls.each { |s| run(s, '建表') }

# ---------------------------------------------------------------- 查询定义（交付物）

module Reporting
  module_function

  # 分站 · 运营预览：读当日最近一条预览修订；无记录 => 未预览
  def station_preview(station, date)
    DB[:preview_revisions]
      .where(station_id: station, business_date: date)
      .order(Sequel.desc(:created_at), Sequel.desc(:id))
      .select(:revision, :boxes)
      .limit(1)
  end

  # 分站 · 确认报表：读当日最近一条未撤销正式修订，注明采用的确切预览与批准批号
  def station_official(station, date)
    DB[:official_revisions]
      .where(station_id: station, business_date: date, withdrawn: false)
      .order(Sequel.desc(:created_at), Sequel.desc(:id))
      .select(:revision, :boxes, :preview_revision, :approval_batch)
      .limit(1)
  end

  # 批准单生效后站点引用固定：正式版必须同时吻合 站点 + 指定修订 + 批准批号，且未撤销
  def req_official_join
    {Sequel[:o][:station_id] => Sequel[:r][:station_id],
     Sequel[:o][:revision] => Sequel[:r][:required_revision],
     Sequel[:o][:approval_batch] => Sequel[:r][:batch_id],
     Sequel[:o][:withdrawn] => false}
  end

  def reqs = DB[Sequel[:approval_batch_requirements].as(:r)]
  def officials = Sequel[:official_revisions].as(:o)

  # 完成范围（留待核）：批内尚未到齐的站点正式修订
  def pending_requirements(batch_id)
    reqs
      .left_join(officials, req_official_join)
      .where(Sequel[:r][:batch_id] => batch_id, Sequel[:o][:id] => nil)
      .select(Sequel[:r][:station_id], Sequel[:r][:required_revision])
  end

  # 区域当前生效批准批：已批准（未重开）且完成范围内每站正式修订都到齐的最新一批
  def effective_batch(region, date)
    missing = reqs
                .left_join(officials, req_official_join)
                .where(Sequel[:r][:batch_id] => Sequel[:b][:id], Sequel[:o][:id] => nil)
                .select(Sequel[:r][:station_id])
    DB[Sequel[:approval_batches].as(:b)]
      .where(Sequel[:b][:region] => region,
             Sequel[:b][:business_date] => date,
             Sequel[:b][:status] => 'approved')
      .exclude(missing.exists)
      .order(Sequel.desc(Sequel[:b][:effective_at]))
      .select(Sequel[:b][:id])
      .limit(1)
  end

  # 区域合计：按生效批指定的每站正式修订求和（已批准且完成的空分区 boxes=0 计入）
  def region_total(batch_id)
    reqs
      .join(officials, req_official_join)
      .where(Sequel[:r][:batch_id] => batch_id)
      .select(Sequel.function(:coalesce, Sequel.function(:sum, Sequel[:o][:boxes]), 0).as(:total))
  end

  # 出具报告：按当次实际正式版快照各行
  def issue_report_lines(report_id, batch_id)
    reqs
      .join(officials, req_official_join)
      .where(Sequel[:r][:batch_id] => batch_id)
      .select(report_id, Sequel[:r][:station_id],
              Sequel[:o][:id].as(:official_revision_id), Sequel[:o][:boxes])
  end

  # 已出具报告重读：按当次实际正式版，不受后续撤销/重开影响
  def report_total(report_id)
    DB[:region_report_lines]
      .where(report_id: report_id)
      .select(Sequel.function(:coalesce, Sequel.function(:sum, :boxes), 0).as(:total))
  end
end

def issue_report(report_id, region, date, batch_id, issued_at)
  ins(:region_reports, id: report_id, region: region, business_date: date,
                       batch_id: batch_id, issued_at: issued_at)
  run(DB[:region_report_lines].insert_sql(
        [:report_id, :station_id, :official_revision_id, :boxes],
        Reporting.issue_report_lines(report_id, batch_id)),
      "出具报告 ##{report_id}：快照当次实际正式版")
end

# ---------------------------------------------------------------- 场景核验

D = '2026-12-08'

puts "\n========== 第 1 步：r1 批准，A p1=50/f1=47，B f1=8 =========="
ins(:approval_batches, id: 'r1', region: 'R', business_date: D, status: 'approved', effective_at: '2026-12-08 10:00:00')
ins(:approval_batch_requirements, batch_id: 'r1', station_id: 'A', required_revision: 'f1')
ins(:approval_batch_requirements, batch_id: 'r1', station_id: 'B', required_revision: 'f1')
ins(:preview_revisions, station_id: 'A', business_date: D, revision: 'p1', boxes: 50, created_at: '2026-12-08 08:00:00')
ins(:official_revisions, station_id: 'A', business_date: D, revision: 'f1', boxes: 47, preview_revision: 'p1', approval_batch: 'r1', withdrawn: false, created_at: '2026-12-08 09:00:00')
ins(:official_revisions, station_id: 'B', business_date: D, revision: 'f1', boxes: 8, preview_revision: nil, approval_batch: 'r1', withdrawn: false, created_at: '2026-12-08 09:05:00')

row = first_row(Reporting.station_preview('A', D), 'Q1 分站运营预览（A）')
check('A 站预览', row && [row[:revision], row[:boxes]], ['p1', 50])
row = first_row(Reporting.station_official('A', D), 'Q1 分站确认报表（A）')
check('A 站正式（含采用预览与批准批号）', row && [row[:revision], row[:boxes], row[:preview_revision], row[:approval_batch]], ['f1', 47, 'p1', 'r1'])
row = first_row(Reporting.station_preview('B', D), 'Q1 分站运营预览（B，尚无预览资料）')
check('B 站预览', row ? row[:boxes] : '未预览', '未预览')

batch = scalar(Reporting.effective_batch('R', D), 'Q2 区域当前生效批准批')
check('生效批准批', batch, 'r1')
check('区域合计', scalar(Reporting.region_total(batch), 'Q2 区域合计（r1）'), 55)
issue_report(1, 'R', D, 'r1', '2026-12-08 18:00:00')
check('报告 #1 合计', scalar(Reporting.report_total(1)), 55)

puts "\n========== 第 2 步：A 预览 p2=63，A 新正式 f2=60 采用 p1、批 r2；B 的 r2 正式版未到 =========="
ins(:preview_revisions, station_id: 'A', business_date: D, revision: 'p2', boxes: 63, created_at: '2026-12-08 11:00:00')
ins(:preview_revisions, station_id: 'B', business_date: D, revision: 'p2', boxes: 12, created_at: '2026-12-08 11:05:00')
ins(:approval_batches, id: 'r2', region: 'R', business_date: D, status: 'approved', effective_at: '2026-12-08 11:30:00')
ins(:approval_batch_requirements, batch_id: 'r2', station_id: 'A', required_revision: 'f2')
ins(:approval_batch_requirements, batch_id: 'r2', station_id: 'B', required_revision: 'f2')
ins(:official_revisions, station_id: 'A', business_date: D, revision: 'f2', boxes: 60, preview_revision: 'p1', approval_batch: 'r2', withdrawn: false, created_at: '2026-12-08 11:40:00')

row = first_row(Reporting.station_preview('A', D), 'Q1 分站运营预览（A，已更新）')
check('A 站预览', row && [row[:revision], row[:boxes]], ['p2', 63])
row = first_row(Reporting.station_official('A', D), 'Q1 分站确认报表（A，站点先行）')
check('A 站正式（f2 采用的确切预览是 p1 而非 p2）', row && [row[:revision], row[:boxes], row[:preview_revision], row[:approval_batch]], ['f2', 60, 'p1', 'r2'])

batch = scalar(Reporting.effective_batch('R', D), 'Q2 区域当前生效批准批（r2 未齐，不切版）')
check('生效批准批', batch, 'r1')
check('区域合计仍读 r1', scalar(Reporting.region_total(batch), 'Q2 区域合计'), 55)
check('已签报告 #1 复核', scalar(Reporting.report_total(1)), 55)
rows = run(Reporting.pending_requirements('r2').sql, 'Q2 完成范围：r2 留待核站点')
check('r2 留待核', rows.map { |r| [r[:station_id], r[:required_revision]] }, [['B', 'f2']])

puts "\n========== 第 3 步：B 给一份 0 却写 r1 —— 不在 r1/r2 指定的正式版内 =========="
ins(:official_revisions, station_id: 'B', business_date: D, revision: 'f2', boxes: 0, preview_revision: 'p2', approval_batch: 'r1', withdrawn: false, created_at: '2026-12-08 12:00:00')

rows = run(Reporting.pending_requirements('r2').sql, 'Q2 完成范围：r2 留待核站点（批号不符不计入）')
check('r2 留待核', rows.map { |r| [r[:station_id], r[:required_revision]] }, [['B', 'f2']])
check('r1 合计不被错批行的修订污染', scalar(Reporting.region_total('r1'), 'Q2 区域合计（r1，修订不符不重复计入）'), 55)
batch = scalar(Reporting.effective_batch('R', D))
check('生效批准批', batch, 'r1')
check('区域合计', scalar(Reporting.region_total(batch)), 55)

puts "\n========== 第 4 步：B 补 r2 空分区回执（0）—— r2 到齐，区域切版 =========="
ins(:official_revisions, station_id: 'B', business_date: D, revision: 'f2', boxes: 0, preview_revision: 'p2', approval_batch: 'r2', withdrawn: false, created_at: '2026-12-08 12:30:00')

rows = run(Reporting.pending_requirements('r2').sql, 'Q2 完成范围：r2 留待核站点')
check('r2 留待核', rows, [])
batch = scalar(Reporting.effective_batch('R', D), 'Q2 区域当前生效批准批')
check('生效批准批', batch, 'r2')
check('区域合计（空分区按 0）', scalar(Reporting.region_total(batch), 'Q2 区域合计（r2）'), 60)
issue_report(2, 'R', D, 'r2', '2026-12-08 19:00:00')
check('报告 #2 合计', scalar(Reporting.report_total(2)), 60)

puts "\n========== 第 5 步：重开 r2，A 的 f2 被撤销 —— 新查询退回最近完整的 r1 =========="
run(DB[:approval_batches].where(id: 'r2').update_sql(status: 'reopened'), '重开 r2')
run(DB[:official_revisions].where(station_id: 'A', business_date: D, revision: 'f2', approval_batch: 'r2').update_sql(withdrawn: true), '撤销 A 的 f2')

batch = scalar(Reporting.effective_batch('R', D), 'Q2 区域当前生效批准批（退版）')
check('生效批准批', batch, 'r1')
check('区域合计退回 r1', scalar(Reporting.region_total(batch), 'Q2 区域合计'), 55)
check('已签报告 #2 按当次实际正式版复核', scalar(Reporting.report_total(2), 'Q2 报告 #2 重读'), 60)
check('已签报告 #1 复核', scalar(Reporting.report_total(1)), 55)
row = first_row(Reporting.station_official('A', D), 'Q1 分站确认报表（A，f2 已撤销）')
check('A 站正式退回 f1', row && [row[:revision], row[:boxes], row[:approval_batch]], ['f1', 47, 'r1'])

puts "\n========== 结果 =========="
if $failures.zero?
  puts '全部通过'
else
  puts "#{$failures} 项未通过"
  exit 1
end
