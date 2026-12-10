# frozen_string_literal: true

# 纯标准库断言测试：ruby spec/versioned_reports/versioned_reports_spec.rb
require_relative '../../lib/versioned_reports'

class Spec
  def initialize
    @assertions = 0
    @failures = []
  end

  def check(description)
    yield
    @assertions += 1
    puts "  ok - #{description}"
  rescue StandardError => e
    @failures << [description, e]
    puts "FAIL - #{description}: #{e.class}: #{e.message}"
  end

  def assert_equal(expected, actual, label = nil)
    raise "#{label || 'value'} 期望 #{expected.inspect}，实际 #{actual.inspect}" unless expected == actual
  end

  def assert_nil(actual, label = nil)
    raise "#{label || 'value'} 期望 nil，实际 #{actual.inspect}" unless actual.nil?
  end

  def assert_raises(klass, label = nil)
    yield
    raise "#{label || 'block'} 期望抛出 #{klass}"
  rescue klass => e
    e
  end

  def report
    puts "\n#{@assertions} 项断言，#{@failures.size} 项失败"
    exit(1) unless @failures.empty?
  end
end

def line(store, value, region)
  VersionedReports::Line.new(store: store, value: value, region: region)
end

spec = Spec.new
URI = 'https://download.example.test/daily'
DATE = '2026-11-30'
NORTH = '基线-甲区'
SOUTH = '基线-另一地区'

ledger = VersionedReports::Ledger.new(clock: -> { Time.utc(2026, 12, 1, 9) })

puts '场景一：同一下载地址，更正先于全量、同名基线隔离、重发不重算'

north_v2_correction = VersionedReports.correction_packet(
  packet_id: 'north-v2-corr', business_date: DATE, baseline: NORTH, edition: 2,
  amends_edition: 2, lines: [line('甲', 9, '甲区')], received_at: Time.utc(2026, 11, 28, 8)
)
ledger.receive(north_v2_correction, source_uri: URI)

spec.check('v2 更正先到、全量缺件时：等待发布并给出缺口，不提前产生合计') do
  view = ledger.latest_view(DATE, NORTH)
  spec.assert_equal(:waiting, view.status)
  spec.assert_nil(view.grand_total)
  spec.assert_equal([], view.store_values.keys)
  gaps = ledger.gaps(DATE, NORTH)
  spec.assert_equal(1, gaps.size)
  spec.assert_equal(2, gaps.first.edition)
end

ledger.receive(
  VersionedReports.full_packet(packet_id: 'north-v1-full', business_date: DATE, baseline: NORTH,
                               edition: 1, lines: [line('甲', 5, '甲区'), line('乙', 2, '甲区')],
                               received_at: Time.utc(2026, 11, 29, 8)),
  source_uri: URI
)

spec.check('v1 全量到齐：可查看 v1 合计 7（甲 5、乙 2）') do
  view = ledger.latest_view(DATE, NORTH)
  spec.assert_equal(:published, view.status)
  spec.assert_equal(1, view.edition)
  spec.assert_equal(7, view.grand_total)
  spec.assert_equal(5, view.value_of('甲'))
  spec.assert_equal(2, view.value_of('乙'))
end

spec.check('v2 仍缺底稿：缺口可查，已确认的 v1 不受影响') do
  gaps = ledger.gaps(DATE, NORTH)
  spec.assert_equal(1, gaps.size)
  spec.assert_equal(2, gaps.first.edition)
  spec.assert_equal(7, ledger.latest_view(DATE, NORTH).grand_total)
end

ledger.receive(
  VersionedReports.full_packet(packet_id: 'south-v2-full', business_date: DATE, baseline: SOUTH,
                               edition: 2, lines: [line('丙', 100, '另一地区')],
                               received_at: Time.utc(2026, 11, 29, 10)),
  source_uri: URI
)

spec.check('同名 v2 但属另一地区基线：甲区更正继续等待自己的底稿，不跨基线串数') do
  spec.assert_equal(1, ledger.gaps(DATE, NORTH).size)
  north_view = ledger.latest_view(DATE, NORTH)
  spec.assert_equal(7, north_view.grand_total)
  south_view = ledger.latest_view(DATE, SOUTH)
  spec.assert_equal(100, south_view.grand_total)
  spec.assert_nil(south_view.value_of('乙'), '乙属于甲区基线')
  spec.assert_nil(south_view.value_of('甲'), '甲属于甲区基线')
end

ledger.receive(
  VersionedReports.full_packet(packet_id: 'north-v2-full', business_date: DATE, baseline: NORTH,
                               edition: 2, lines: [line('甲', 6, '甲区'), line('乙', 4, '甲区')],
                               received_at: Time.utc(2026, 11, 30, 8)),
  source_uri: URI
)

spec.check('真正的 v2 到齐：更正后的甲取 9（覆盖全量 6），合计 13 才发布') do
  view = ledger.latest_view(DATE, NORTH)
  spec.assert_equal(2, view.edition)
  spec.assert_equal(9, view.value_of('甲'))
  spec.assert_equal(4, view.value_of('乙'))
  spec.assert_equal(13, view.grand_total)
  spec.assert_equal([], ledger.gaps(DATE, NORTH))
end

first_v1_seq = ledger.receipts(business_date: DATE, baseline: NORTH)
                     .find { |receipt| receipt.packet.packet_id == 'north-v1-full' }.seq
resend_seq = nil
spec.check('重发整个 v1：新增接收记录但不重算，历史 v1 合计仍为 7') do
  receipt = ledger.receive(
    VersionedReports.full_packet(packet_id: 'north-v1-full-resend', business_date: DATE,
                                 baseline: NORTH, edition: 1,
                                 lines: [line('甲', 5, '甲区'), line('乙', 2, '甲区')],
                                 received_at: Time.utc(2026, 12, 2, 8)),
    source_uri: URI
  )
  resend_seq = receipt.seq
  spec.assert_equal(7, ledger.published_revision(DATE, NORTH, 1).grand_total)
  spec.assert_equal(13, ledger.latest_view(DATE, NORTH).grand_total)
end

spec.check('可从每条接收记录打开当次真实来源（报文 + 同一下载地址）') do
  original, original_uri = ledger.open_source(first_v1_seq)
  resend, resend_uri = ledger.open_source(resend_seq)
  spec.assert_equal('north-v1-full', original.packet_id)
  spec.assert_equal('north-v1-full-resend', resend.packet_id)
  spec.assert_equal(URI, original_uri)
  spec.assert_equal(URI, resend_uri)
  spec.assert_raises(VersionedReports::RevisionNotFound) { ledger.open_source(999_999) }
end

puts
puts '场景二：同一请求内的跨区转移，只到齐一边不先减后加，最小读取范围'

DATE2 = '2026-12-05'
EAST = '基线-东'
WEST = '基线-西'
EAST_REGION = '东地区'
WEST_REGION = '西地区'
CLOSED_BASELINE = '基线-已结账'
CLOSED_REGION = '已结账地区'

ledger.receive(
  VersionedReports.full_packet(packet_id: 'east-v1', business_date: DATE2, baseline: EAST,
                               edition: 1,
                               lines: [line('东1', 10, EAST_REGION), line('东2', 5, EAST_REGION)],
                               received_at: Time.utc(2026, 12, 3, 8)),
  source_uri: URI
)

transfer = VersionedReports.transfer_packet(
  packet_id: 'move-east2-west', business_date: DATE2,
  baselines: [EAST, WEST],
  moves: [VersionedReports::Move.new(store: '东2', from_region: EAST_REGION, to_region: WEST_REGION)],
  received_at: Time.utc(2026, 12, 4, 8)
)
ledger.receive(transfer, source_uri: URI)

spec.check('只到齐一边：转移挂起，原东地区报表保持不变（不先减后加）') do
  half_reader = VersionedReports::ScopedReader.new(
    ledger, baselines: [EAST, WEST], regions: [EAST_REGION, WEST_REGION], business_date: DATE2
  )
  error = spec.assert_raises(VersionedReports::TransferPending) do
    ledger.confirm_transfer('move-east2-west', half_reader)
  end
  spec.assert_equal([WEST], error.missing_sides)
  east = ledger.latest_view(DATE2, EAST)
  spec.assert_equal(15, east.grand_total)
  spec.assert_equal(EAST_REGION, east.region_of('东2'))
  spec.assert_equal(true, ledger.pending_transfer?('move-east2-west'))
end

spec.check('月卷已结账的余下范围：越界读取被拒绝，确认范围不含第三个地区') do
  trespasser = VersionedReports::ScopedReader.new(
    ledger, baselines: [EAST, WEST], regions: [EAST_REGION, WEST_REGION], business_date: DATE2
  )
  spec.assert_raises(VersionedReports::ScopeViolation) do
    trespasser.packets_for_baseline(CLOSED_BASELINE, DATE2)
  end
  spec.assert_equal(false, trespasser.scope.covers?(CLOSED_BASELINE, CLOSED_REGION))
  spec.assert_equal(true, trespasser.scope.covers?(EAST, EAST_REGION))
end

ledger.receive(
  VersionedReports.full_packet(packet_id: 'west-v1', business_date: DATE2, baseline: WEST,
                               edition: 1, lines: [line('西1', 7, WEST_REGION)],
                               received_at: Time.utc(2026, 12, 4, 12)),
  source_uri: URI
)

reader = VersionedReports::ScopedReader.new(
  ledger, baselines: [EAST, WEST], regions: [EAST_REGION, WEST_REGION], business_date: DATE2
)
spec.check('两边到齐：转移原子生效，东 10、西 12，批准留痕且读取范围只限两个地区') do
  approval = ledger.confirm_transfer('move-east2-west', reader)
  spec.assert_equal(:transfer, approval.kind)
  spec.assert_equal({ EAST_REGION => 15, WEST_REGION => 7 }, approval.region_totals_before)
  spec.assert_equal({ EAST_REGION => 10, WEST_REGION => 12 }, approval.region_totals_after)
  spec.assert_equal(false, ledger.pending_transfer?('move-east2-west'))
  spec.assert_equal(WEST_REGION, ledger.latest_view(DATE2, WEST).region_of('东2'))
  spec.assert_nil(ledger.latest_view(DATE2, EAST).region_of('东2'), '东2 已迁出东基线')
  spec.assert_equal(10, ledger.latest_view(DATE2, EAST).grand_total)
  spec.assert_equal(12, ledger.latest_view(DATE2, WEST).grand_total)
  spec.assert_equal([EAST, WEST], approval.access_scope.baselines)
  spec.assert_equal([EAST_REGION, WEST_REGION], approval.access_scope.regions.sort)
  spec.assert_equal(false, approval.access_scope.covers?(CLOSED_BASELINE, CLOSED_REGION))
end

separate_correction = VersionedReports.correction_packet(
  packet_id: 'west-v2-corr', business_date: DATE2, baseline: WEST, edition: 2,
  amends_edition: 1, lines: [line('西1', 8, WEST_REGION)],
  received_at: Time.utc(2026, 12, 4, 14)
)
ledger.receive(separate_correction, source_uri: URI)

spec.check('同业务日期、明示不同版次的单独更正：按批准次序留痕，最终合计与截点可查') do
  corr_reader = VersionedReports::ScopedReader.new(
    ledger, baselines: [WEST], regions: [WEST_REGION], business_date: DATE2
  )
  corr_approval = ledger.confirm_correction('west-v2-corr', corr_reader)
  spec.assert_equal(:correction, corr_approval.kind)
  approvals = ledger.approvals(DATE2)
  spec.assert_equal([:transfer, :correction], approvals.map(&:kind))
  spec.assert_equal([1, 2], approvals.map(&:seq))
  spec.assert_equal(13, ledger.latest_view(DATE2, WEST).grand_total)
  spec.assert_equal(10, ledger.latest_view(DATE2, EAST).grand_total)
  spec.assert_equal([], ledger.gaps(DATE2, WEST), '单独更正批准后不再挂缺口')
  west_cutoff = ledger.region_cutoffs(DATE2, WEST)
  spec.assert_equal(13, west_cutoff[WEST_REGION][:total])
  spec.assert_equal(true, west_cutoff[WEST_REGION].key?(:at))
end

puts
puts '场景三：转移整单校验，归属不符时整单作废、无中间态'

spec.check('apply_moves! 遇归属不符抛 InvalidTransfer，且不产生任何部分扣减') do
  values = { '东1' => 10, '东2' => 5 }
  regions = { '东1' => EAST_REGION, '东2' => EAST_REGION }
  bad_move = VersionedReports::Move.new(store: '东2', from_region: WEST_REGION, to_region: '别处')
  spec.assert_raises(VersionedReports::InvalidTransfer) do
    VersionedReports::Materializer.apply_moves!(values, regions, [bad_move])
  end
  spec.assert_equal(EAST_REGION, regions['东2'])
end

spec.report
