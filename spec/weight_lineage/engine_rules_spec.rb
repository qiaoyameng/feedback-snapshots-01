# frozen_string_literal: true

$LOAD_PATH.unshift(File.expand_path('../../lib', __dir__))

require 'weight_lineage'
require_relative 'lineage_helper'

RSpec.describe WeightLineage::Engine, '净重反查规则' do
  include LineageHelper

  describe '已签原净重优先' do
    it '原样直传字段可从成品回到原文件、实际表头、原值与版次' do
      with_tmp_dir do |dir|
        files = {
          'inbox/net.csv' => "业务号,供应商,净重,凭证号\nBIZ-1,测试供应商,20,NET-1\n"
        }
        contract = contract_with(sources: [source(
          'DOC-NET-1', 'inbox/net.csv', 'net', status: 'signed', version: 'NET-V1', unit: 'kg'
        )])
        task = write_task(dir, contract, files)
        out = File.join(dir, 'out')

        result = run_job(task, out)
        determination = result.find('BIZ-1')

        expect(determination.published?).to be(true)
        expect(determination.net_value).to eq('20')
        expect(determination.basis).to eq('signed_original_net')
        participant = determination.participants.first
        expect(participant.field.source_entry.path).to eq('inbox/net.csv')
        expect(participant.field.actual_header).to eq('净重')
        expect(participant.field.raw_value).to eq('20')
        expect(participant.field.source_entry.version).to eq('NET-V1')
        expect(participant.resolution.credential.id).to eq('IDENTITY_SAME_UNIT')

        credential = read_json(File.join(out, 'runs', 'spec-run', 'lineage_credential.json'))
        item = credential['determinations'].first
        expect(item['credential_id']).to include('BIZ-1')
        expect(item['participants'][0]['source_path']).to eq('inbox/net.csv')
        expect(item['participants'][0]['document_version']).to eq('NET-V1')
      end
    end
  end

  describe '同一业务号毛皮重核净' do
    it '吨毛重与千克皮重分别换算后核净为 20' do
      with_tmp_dir do |dir|
        files = {
          'inbox/gross.csv' => "业务号,供应商,毛重,凭证号\nBIZ-2,测试供应商,0.025,G-2\n",
          'inbox/tare.csv' => "业务号,供应商,皮重,凭证号\nBIZ-2,测试供应商,5,T-2\n"
        }
        contract = contract_with(sources: [
          source('DOC-G-2', 'inbox/gross.csv', 'gross', version: 'GROSS-V1', unit: 't'),
          source('DOC-T-2', 'inbox/tare.csv', 'tare', version: 'TARE-V1', unit: 'kg')
        ])
        task = write_task(dir, contract, files)

        result = run_job(task, File.join(dir, 'out'))
        determination = result.find('BIZ-2')

        expect(determination.published?).to be(true)
        expect(determination.net_value).to eq('20')
        expect(determination.basis).to eq('gross_minus_tare')
        gross = determination.participants.find { |p| p.field.role == 'gross' }
        tare = determination.participants.find { |p| p.field.role == 'tare' }
        expect(gross.to_h['normalized_value_kg']).to eq('25')
        expect(gross.resolution.credential.id).to eq('CV-T-KG-V1')
        expect(WeightLineage::DecimalHelper.format(gross.resolution.factor)).to eq('1000')
        expect(tare.to_h['normalized_value_kg']).to eq('5')
        expect(determination.formula).to include('25kg', '5kg', '20kg')
      end
    end

    it '皮重数值相同但业务号不同时不得建立依赖' do
      with_tmp_dir do |dir|
        files = {
          'inbox/gross.csv' => "业务号,供应商,毛重\nBIZ-2,测试供应商,0.025\n",
          'inbox/tare.csv' => "业务号,供应商,皮重\nBIZ-9,测试供应商,5\n"
        }
        contract = contract_with(sources: [
          source('DOC-G-2', 'inbox/gross.csv', 'gross', unit: 't'),
          source('DOC-T-9', 'inbox/tare.csv', 'tare', unit: 'kg')
        ])
        task = write_task(dir, contract, files)

        result = run_job(task, File.join(dir, 'out'))

        biz2 = result.find('BIZ-2')
        biz9 = result.find('BIZ-9')
        expect(biz2.published?).to be(false)
        expect(biz2.net_value).to be_nil
        expect(biz2.hold_reasons.join).to include('缺少有效皮重')
        expect(biz2.participants).to be_empty
        expect(biz9.published?).to be(false)
        expect(biz9.hold_reasons.join).to include('缺少有效毛重')

        tare_source_rows = result.source_reports
                                .find { |report| report[:entry].id == 'DOC-T-9' }[:parsed].rows
        expect(tare_source_rows.map { |row| row['业务号'] }).to eq(['BIZ-9'])
        expect(result.determinations.map(&:business_number)).to eq(%w[BIZ-2 BIZ-9])
      end
    end
  end

  describe '版次与审批' do
    it '待批新皮重不替代旧凭据；批准后净重与血缘一起改到 21，旧依赖归档' do
      with_tmp_dir do |dir|
        files = {
          'inbox/gross.csv' => "业务号,供应商,毛重,凭证号\nBIZ-2,测试供应商,0.025,G-2\n",
          'inbox/tare_v1.csv' => "业务号,供应商,皮重,凭证号\nBIZ-2,测试供应商,5,T-2-V1\n",
          'inbox/tare_v2_pending.csv' => "业务号,供应商,皮重,凭证号\nBIZ-2,测试供应商,4,T-2-V2\n",
          'inbox/tare_v2_approved.csv' => "业务号,供应商,皮重,凭证号\nBIZ-2,测试供应商,4,T-2-V2\n"
        }
        gross_entry = source('DOC-G-2', 'inbox/gross.csv', 'gross', unit: 't')
        tare_v1 = source('DOC-T-1', 'inbox/tare_v1.csv', 'tare', version: 'TARE-V1', unit: 'kg')
        pending_v2 = source(
          'DOC-T-2-PENDING', 'inbox/tare_v2_pending.csv', 'tare',
          status: 'received_pending_approval', version: 'TARE-V2',
          chain: 'CHAIN-BIZ2', sequence: 2, supersedes: 'DOC-T-1', unit: 'kg'
        )
        approved_v2 = source(
          'DOC-T-2-APPROVED', 'inbox/tare_v2_approved.csv', 'tare',
          version: 'TARE-V2', approved_at: '2026-12-08',
          chain: 'CHAIN-BIZ2', sequence: 2, supersedes: 'DOC-T-1', unit: 'kg'
        )

        task = write_task(dir, contract_with(sources: [gross_entry, tare_v1]), files)
        out = File.join(dir, 'out')

        first = run_job(task, out, label: 'run1')
        expect(first.find('BIZ-2').net_value).to eq('20')
        expect(first.ledger.smarter_csv_read_count).to eq(2)

        File.write(
          File.join(task, 'contract.json'),
          JSON.pretty_generate(contract_with(sources: [gross_entry, tare_v1, pending_v2]))
        )
        second = run_job(task, out, label: 'run2')
        biz2_pending = second.find('BIZ-2')
        expect(biz2_pending.net_value).to eq('20')
        expect(biz2_pending.participants.find { |p| p.field.role == 'tare' }.field.raw_value).to eq('5')
        expect(biz2_pending.ignored_dependencies.map { |i| i['source_id'] }).to include('DOC-T-2-PENDING')
        expect(second.ledger.smarter_csv_read_count).to eq(1)
        expect(second.ledger.cache_hits.size).to eq(2)

        File.write(
          File.join(task, 'contract.json'),
          JSON.pretty_generate(contract_with(sources: [gross_entry, tare_v1, approved_v2]))
        )
        third = run_job(task, out, label: 'run3')
        biz2_new = third.find('BIZ-2')
        expect(biz2_new.net_value).to eq('21')
        tare_participant = biz2_new.participants.find { |p| p.field.role == 'tare' }
        expect(tare_participant.field.source_entry.id).to eq('DOC-T-2-APPROVED')
        expect(tare_participant.field.raw_value).to eq('4')
        expect(biz2_new.superseded_chain.map { |item| item['source_id'] }).to include('DOC-T-1')
        change = third.changes.find { |item| item['business_number'] == 'BIZ-2' }
        expect(change['previous_net_kg']).to eq('20')
        expect(change['current_net_kg']).to eq('21')

        state = read_json(File.join(out, 'state.json'))
        archived = state['history'].find { |entry| entry['business_number'] == 'BIZ-2' }
        expect(archived['previous_determination']['net_weight']['value']).to eq('20')
        expect(archived['previous_determination']['participants'].size).to eq(2)
      end
    end
  end

  describe '后来独立批的重复与冲突' do
    it '同版本等值原件重复时两份均可追' do
      with_tmp_dir do |dir|
        files = {
          'inbox/net_a.csv' => "业务号,供应商,净重\nBIZ-DUP,测试供应商,20\n",
          'inbox/net_b.csv' => "业务号,供应商,净重\nBIZ-DUP,测试供应商,20\n"
        }
        contract = contract_with(sources: [
          source('DOC-NET-A', 'inbox/net_a.csv', 'net', status: 'signed',
                version: 'NET-V1', batch_id: 'BATCH-A', unit: 'kg'),
          source('DOC-NET-B', 'inbox/net_b.csv', 'net', status: 'signed',
                version: 'NET-V1', batch_id: 'BATCH-B-LATER', unit: 'kg')
        ])
        task = write_task(dir, contract, files)

        result = run_job(task, File.join(dir, 'out'))
        determination = result.find('BIZ-DUP')
        expect(determination.published?).to be(true)
        expect(determination.net_value).to eq('20')
        expect(determination.participants.size).to eq(2)
        expect(determination.duplicates.size).to eq(1)
        sources_used = determination.participants.map { |p| p.field.source_entry.id }.sort
        expect(sources_used).to eq(%w[DOC-NET-A DOC-NET-B])
      end
    end

    it '互不相容的独立批原件置待核且不发布' do
      with_tmp_dir do |dir|
        files = {
          'inbox/net_a.csv' => "业务号,供应商,净重\nBIZ-CONF,测试供应商,20\n",
          'inbox/net_b.csv' => "业务号,供应商,净重\nBIZ-CONF,测试供应商,21\n"
        }
        contract = contract_with(sources: [
          source('DOC-NET-A', 'inbox/net_a.csv', 'net', status: 'signed',
                version: 'NET-V1', batch_id: 'BATCH-A', unit: 'kg'),
          source('DOC-NET-B', 'inbox/net_b.csv', 'net', status: 'signed',
                version: 'NET-V2', batch_id: 'BATCH-B-LATER', unit: 'kg')
        ])
        task = write_task(dir, contract, files)

        result = run_job(task, File.join(dir, 'out'))
        determination = result.find('BIZ-CONF')
        expect(determination.published?).to be(false)
        expect(determination.net_value).to be_nil
        expect(determination.hold_reasons.join).to include('互不相容')
      end
    end
  end

  describe '发布闸门' do
    it '换算凭据无法证实时不发布净量' do
      with_tmp_dir do |dir|
        files = {
          'inbox/gross.csv' => "业务号,供应商,毛重\nBIZ-G,测试供应商,30000\n",
          'inbox/tare.csv' => "业务号,供应商,皮重\nBIZ-G,测试供应商,5\n"
        }
        contract = contract_with(
          conversions: [kg_credential],
          sources: [
            source('DOC-G', 'inbox/gross.csv', 'gross', unit: 'g'),
            source('DOC-T', 'inbox/tare.csv', 'tare', unit: 'kg')
          ]
        )
        task = write_task(dir, contract, files)

        result = run_job(task, File.join(dir, 'out'))
        determination = result.find('BIZ-G')
        expect(determination.published?).to be(false)
        expect(determination.hold_reasons.join).to include('g→kg')
      end
    end

    it '无效皮重（非数值、负数、大于毛重）均不发布' do
      cases = {
        'non_numeric' => ["BIZ-X,测试供应商,0.025\n", "BIZ-X,测试供应商,abc\n", /皮重值无效/],
        'negative' => ["BIZ-X,测试供应商,0.025\n", "BIZ-X,测试供应商,-5\n", /皮重值无效/],
        'tare_exceeds_gross' => ["BIZ-X,测试供应商,0.01\n", "BIZ-X,测试供应商,50\n", /无效皮重/]
      }

      cases.each do |case_name, (gross_row, tare_row, reason_pattern)|
        with_tmp_dir do |dir|
          files = {
            'inbox/gross.csv' => "业务号,供应商,毛重\n#{gross_row}",
            'inbox/tare.csv' => "业务号,供应商,皮重\n#{tare_row}"
          }
          contract = contract_with(sources: [
            source('DOC-G', 'inbox/gross.csv', 'gross', unit: 't'),
            source('DOC-T', 'inbox/tare.csv', 'tare', unit: 'kg')
          ])
          task = write_task(dir, contract, files)
          result = run_job(task, File.join(dir, "out-#{case_name}"))
          determination = result.find('BIZ-X')
          expect(determination.published?).to be(false)
          expect(determination.hold_reasons.join).to match(reason_pattern)
        end
      end
    end
  end

  describe '增量作业与缓存' do
    it '后补换算凭据后零次重读来件，已通过重量复用，待核项解锁' do
      with_tmp_dir do |dir|
        files = {
          'inbox/net.csv' => "业务号,供应商,净重\nBIZ-OK,测试供应商,20\n",
          'inbox/gross_g.csv' => "业务号,供应商,毛重\nBIZ-NEW,测试供应商,30000\n",
          'inbox/tare.csv' => "业务号,供应商,皮重\nBIZ-OK,测试供应商,5\nBIZ-NEW,测试供应商,5\n"
        }
        sources = [
          source('DOC-NET', 'inbox/net.csv', 'net', status: 'signed', version: 'NET-V1', unit: 'kg'),
          source('DOC-GG', 'inbox/gross_g.csv', 'gross', version: 'G-G', unit: 'g'),
          source('DOC-T', 'inbox/tare.csv', 'tare', version: 'T-V1', unit: 'kg')
        ]
        task = write_task(dir, contract_with(conversions: [kg_credential], sources: sources), files)
        out = File.join(dir, 'out')

        first = run_job(task, out, label: 'inc1')
        expect(first.find('BIZ-OK').net_value).to eq('20')
        expect(first.find('BIZ-NEW').published?).to be(false)
        expect(first.ledger.smarter_csv_read_count).to eq(3)

        g_to_kg = {
          'id' => 'CV-G-KG-V1', 'version' => 'V1', 'from_unit' => 'g', 'to_unit' => 'kg',
          'factor' => '0.001', 'status' => 'approved', 'approved_at' => '2026-12-10'
        }
        updated = contract_with(conversions: [kg_credential, g_to_kg], sources: sources)
        File.write(File.join(task, 'contract.json'), JSON.pretty_generate(updated))

        second = run_job(task, out, label: 'inc2')
        expect(second.ledger.smarter_csv_read_count).to eq(0)
        expect(second.ledger.cache_hits.size).to eq(3)
        expect(second.find('BIZ-OK').reused).to be(true)
        new_weight = second.find('BIZ-NEW')
        expect(new_weight.published?).to be(true)
        expect(new_weight.net_value).to eq('25')
        gross_participant = new_weight.participants.find { |p| p.field.role == 'gross' }
        expect(gross_participant.resolution.credential.id).to eq('CV-G-KG-V1')

        provenance = read_json(File.join(out, 'runs', 'inc2', 'source_provenance.json'))
        expect(provenance['sources'].all? { |item| item['read_from_cache'] }).to be(true)
      end
    end
  end

  describe '真实 SmarterCSV 收发' do
    it '用 SmarterCSV.generate 写出换列来件后，作业按表头语义正确映射' do
      with_tmp_dir do |dir|
        swapped_path = File.join(dir, 'inbox', 'swapped.csv')
        FileUtils.mkdir_p(File.dirname(swapped_path))
        SmarterCSV.generate(swapped_path, headers: %w[供应商 业务单号 皮重_千克 毛重_吨], verbose: :quiet) do |csv|
          csv << { '供应商' => '测试供应商', '业务单号' => 'BIZ-SWAP', '皮重_千克' => '5', '毛重_吨' => '0.025' }
        end

        contract = contract_with(sources: [
          source(
            'DOC-SWAP', 'inbox/swapped.csv', 'weighing',
            units: { 'gross' => 't', 'tare' => 'kg' }
          )
        ])
        contract['business_number_column'] = %w[业务号 业务单号 biz_no]
        contract['measurement_columns']['gross']['aliases'] = %w[毛重 毛重_吨 gross_weight]
        contract['measurement_columns']['tare']['aliases'] = %w[皮重 皮重_千克 tare_weight]
        task = write_task(dir, contract, {})

        result = run_job(task, File.join(dir, 'out'))
        resolution = result.column_resolutions.first
        expect(resolution.header_order).to eq(%w[供应商 业务单号 皮重_千克 毛重_吨])
        expect(resolution.column_for('gross')[:actual_header]).to eq('毛重_吨')
        expect(resolution.column_for('gross')[:position]).to eq(4)
        determination = result.find('BIZ-SWAP')
        expect(determination.net_value).to eq('20')

        provenance = read_json(File.join(dir, 'out', 'runs', 'spec-run', 'source_provenance.json'))
        expect(provenance['sources'].first['read_engine']).to eq('SmarterCSV::Reader')
        expect(provenance['sources'].first['read_from_cache']).to be(false)
      end
    end
  end
end
