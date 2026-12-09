# frozen_string_literal: true

$LOAD_PATH.unshift(File.expand_path('../../lib', __dir__))

require 'weight_lineage'
require_relative 'lineage_helper'

RSpec.describe 'GSB1109-PERSONAL-63004 样件作业包（SmarterCSV 真实收发）' do
  include LineageHelper

  let(:tmp_root) { Dir.mktmpdir('wl-package-') }
  let(:work_dir) { File.join(tmp_root, 'work', 'task') }
  let(:evidence_dir) { File.join(tmp_root, 'evidence') }

  after { FileUtils.rm_rf(tmp_root) }

  it '跑完四阶段时间线与两个出件，全部叙事核验通过并生成证据总册' do
    index = WeightLineage::Demo.run(
      package_dir: LineageHelper::PACKAGE_DIR,
      work_dir: work_dir,
      evidence_dir: evidence_dir,
      io: StringIO.new
    )

    expect(index[:overall_passed]).to be(true)
    expect(index[:stages].map { |stage| stage[:stage] }).to eq(
      %w[stage1_baseline stage2_pending_amendment stage3_approved_v2 stage4_add_conversion]
    )
    expect(index[:cases].map { |item| item[:case] }).to eq(%w[column_swap new_unit_backfill])

    index[:stages].each do |stage|
      next if stage[:all_passed]

      fail "#{stage[:stage]} 失败: #{stage[:failed_checks].join(', ')}"
    end
    index[:cases].each do |item|
      next if item[:all_passed]

      fail "#{item[:case]} 失败: #{item[:failed_checks].join(', ')}"
    end

    index[:stages].each do |stage|
      checks_path = File.join(
        evidence_dir, 'main', 'runs', stage[:stage], 'scenario_checks.json'
      )
      checks = read_json(checks_path)
      expect(checks['all_passed']).to be(true)
    end

    expect(File.file?(File.join(evidence_dir, 'evidence_index.json'))).to be(true)
    expect(File.file?(File.join(evidence_dir, 'main', 'current', 'lineage_credential.json'))).to be(true)
    expect(File.file?(File.join(evidence_dir, 'main', 'current', 'lineage_fields.csv'))).to be(true)
    expect(File.file?(File.join(evidence_dir, 'cases', 'column_swap', 'current', 'reconciliation.csv'))).to be(true)
    expect(File.file?(File.join(evidence_dir, 'cases', 'new_unit_backfill', 'current', 'reconciliation.csv'))).to be(true)
  end

  it '证据总册记录每一件产物的 sha256' do
    WeightLineage::Demo.run(
      package_dir: LineageHelper::PACKAGE_DIR, work_dir: work_dir, evidence_dir: evidence_dir, io: StringIO.new
    )
    index = read_json(File.join(evidence_dir, 'evidence_index.json'))
    expect(index['artifacts']).not_to be_empty
    index['artifacts'].each do |artifact|
      expect(artifact['sha256']).to match(/\A[0-9a-f]{64}\z/)
      expect(File.file?(File.join(evidence_dir, artifact['path']))).to be(true)
    end
  end
end
