# frozen_string_literal: true

$LOAD_PATH.unshift(File.expand_path('../../lib', __dir__))

require 'weight_lineage'
require_relative 'lineage_helper'
require 'stringio'

RSpec.describe 'bin/weight-lineage CLI' do
  include LineageHelper

  it 'run 子命令执行作业并写出凭据，verify 可反向校验' do
    with_tmp_dir do |dir|
      files = {
        'inbox/net.csv' => "业务号,供应商,净重\nBIZ-CLI,测试供应商,20\n"
      }
      contract = contract_with(sources: [
        source('DOC-CLI-NET', 'inbox/net.csv', 'net', status: 'signed', version: 'NET-V1', unit: 'kg')
      ])
      task = write_task(dir, contract, files)

      stdout = StringIO.new
      status = WeightLineage::CLI.new(
        ['run', task, '--out', File.join(dir, 'out'), '--label', 'cli-run'],
        stdout: stdout, stderr: StringIO.new
      ).run
      expect(status).to eq(0)
      expect(stdout.string).to include('作业完成: cli-run')
      expect(File.file?(File.join(dir, 'out', 'runs', 'cli-run', 'lineage_credential.json'))).to be(true)
      expect(File.file?(File.join(dir, 'out', 'current', 'downstream_net_list.csv'))).to be(true)

      verify_stdout = StringIO.new
      verify_status = WeightLineage::CLI.new(
        ['verify', File.join(dir, 'out')], stdout: verify_stdout, stderr: StringIO.new
      ).run
      expect(verify_status).to eq(0)
      expect(verify_stdout.string).to include('凭据反查校验通过')
    end
  end

  it 'verify 发现成品净量与参与原值反算不一致时返回失败' do
    with_tmp_dir do |dir|
      files = {
        'inbox/gross.csv' => "业务号,供应商,毛重\nBIZ-BAD,测试供应商,0.025\n",
        'inbox/tare.csv' => "业务号,供应商,皮重\nBIZ-BAD,测试供应商,5\n"
      }
      contract = contract_with(sources: [
        source('DOC-G', 'inbox/gross.csv', 'gross', unit: 't'),
        source('DOC-T', 'inbox/tare.csv', 'tare', unit: 'kg')
      ])
      task = write_task(dir, contract, files)
      out = File.join(dir, 'out')
      run_job(task, out, label: 'bad-run')

      credential_path = File.join(out, 'current', 'lineage_credential.json')
      credential = read_json(credential_path)
      credential['determinations'].first['net_weight']['value'] = '999'
      File.write(credential_path, JSON.pretty_generate(credential))

      stderr = StringIO.new
      status = WeightLineage::CLI.new(
        ['verify', credential_path], stdout: StringIO.new, stderr: stderr
      ).run
      expect(status).to eq(1)
      expect(stderr.string).to include('反算净量')
    end
  end
end
