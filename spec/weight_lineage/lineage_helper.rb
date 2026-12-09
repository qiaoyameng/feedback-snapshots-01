# frozen_string_literal: true

require 'json'
require 'fileutils'
require 'tmpdir'

module LineageHelper
  REPO_ROOT = File.expand_path('../..', __dir__)
  PACKAGE_DIR = File.join(REPO_ROOT, 'weight_lineage_task')

  module_function

  def with_tmp_dir
    Dir.mktmpdir('weight-lineage-spec-') do |dir|
      yield dir
    end
  end

  def write_task(dir, contract, files = {})
    FileUtils.mkdir_p(dir)
    File.write(File.join(dir, 'contract.json'), JSON.pretty_generate(contract))
    files.each do |relative_path, content|
      target = File.join(dir, relative_path)
      FileUtils.mkdir_p(File.dirname(target))
      File.write(target, content)
    end
    dir
  end

  def kg_credential(id: 'CV-T-KG-V1', status: 'approved', factor: '1000')
    {
      'id' => id, 'version' => 'V1', 'from_unit' => 't', 'to_unit' => 'kg',
      'factor' => factor, 'status' => status, 'approved_at' => '2026-01-05',
      'issued_by' => '测试计量凭据组', 'basis' => '1t=1000kg'
    }
  end

  def contract_with(sources:, conversions: [kg_credential])
    {
      'contract_id' => 'CT-SPEC-1',
      'task_id' => 'GSB1109-PERSONAL-63004',
      'schema_version' => '1.0',
      'supplier' => { 'code' => 'SUP-T', 'name' => '测试供应商', 'aliases' => ['测试供应商'] },
      'unified_unit' => 'kg',
      'business_number_column' => %w[业务号 biz_no],
      'supplier_column' => %w[供应商 supplier],
      'measurement_columns' => {
        'net' => { 'aliases' => %w[净重 net_weight] },
        'gross' => { 'aliases' => %w[毛重 gross_weight] },
        'tare' => { 'aliases' => %w[皮重 tare_weight] }
      },
      'reference_columns' => { 'voucher' => %w[凭证号 voucher] },
      'units' => { 'kg' => { 'label' => '千克' }, 't' => { 'label' => '吨' }, 'g' => { 'label' => '克' } },
      'conversions' => conversions,
      'sources' => sources
    }
  end

  def source(id, path, kind, **overrides)
    {
      'id' => id, 'path' => path, 'kind' => kind, 'status' => 'approved',
      'version' => "#{id}-V1", 'unit' => 'kg'
    }.merge(overrides)
  end

  def run_job(task_dir, out_dir, label: 'spec-run')
    WeightLineage::Engine.new(task_dir: task_dir, out_dir: out_dir, label: label).run
  end

  def read_json(path)
    JSON.parse(File.read(path))
  end
end
