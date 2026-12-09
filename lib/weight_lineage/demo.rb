# frozen_string_literal: true

require 'json'
require 'digest'
require 'fileutils'
require_relative 'engine'

module WeightLineage
  module ScenarioChecks
    module_function

    def check(name, passed, detail)
      { name: name, passed: !passed ? false : true, detail: detail.to_s }
    end

    def participant(result, business_number, role)
      determination = result.find(business_number)
      return nil unless determination

      determination.participants.find { |participant| participant.field.role == role }
    end

    def evaluate_stage(stage, result)
      checks =
        case stage
        when 'stage1_baseline' then stage1(result)
        when 'stage2_pending_amendment' then stage2(result)
        when 'stage3_approved_v2' then stage3(result)
        when 'stage4_add_conversion' then stage4(result)
        else []
        end
      {
        stage: stage,
        label: result.label,
        all_passed: checks.all? { |item| item[:passed] },
        checks: checks
      }
    end

    def evaluate_case(case_name, result)
      checks =
        case case_name
        when 'column_swap' then column_swap(result)
        when 'new_unit_backfill' then new_unit_backfill(result)
        else []
        end
      {
        case: case_name,
        label: result.label,
        all_passed: checks.all? { |item| item[:passed] },
        checks: checks
      }
    end

    def stage1(result)
      biz001 = result.find('BIZ-001')
      biz002 = result.find('BIZ-002')
      biz003 = result.find('BIZ-003')
      biz004 = result.find('BIZ-004')
      net001 = participant(result, 'BIZ-001', 'net')
      gross002 = participant(result, 'BIZ-002', 'gross')
      tare002 = participant(result, 'BIZ-002', 'tare')
      tare003 = participant(result, 'BIZ-003', 'tare')

      [
        check('样件一: BIZ-001 已签原净重发布 20kg',
              biz001&.published? && biz001.net_value == '20' && biz001.basis == 'signed_original_net',
              "status=#{biz001&.status} net=#{biz001&.net_value} basis=#{biz001&.basis}"),
        check('样件一: 血缘回到 net_signed_biz001.csv 实际表头 净重 原值 20 与 NET-V1 版次',
              net001 && net001.field.source_entry.path.end_with?('net_signed_biz001.csv') &&
                net001.field.actual_header == '净重' && net001.field.raw_value == '20' &&
                net001.field.source_entry.version == 'NET-V1',
              net001 ? "#{net001.field.source_entry.path}:#{net001.field.actual_header}=#{net001.field.raw_value}@#{net001.field.source_entry.version}" : '缺少净重参与字段'),
        check('样件二: BIZ-002 毛皮重核净得 20kg',
              biz002&.published? && biz002.net_value == '20' && biz002.basis == 'gross_minus_tare',
              "net=#{biz002&.net_value} formula=#{biz002&.formula}"),
        check('样件二: 毛重 0.025 吨经 CV-T-KG-V1×1000 换到 25kg',
              gross002 && gross002.field.raw_value == '0.025' && gross002.field.unit == 't' &&
                gross002.resolution.credential.id == 'CV-T-KG-V1' &&
                gross002.to_h['normalized_value_kg'] == '25',
              gross002 ? "raw=#{gross002.field.raw_value}#{gross002.field.unit} norm=#{gross002.to_h['normalized_value_kg']} via #{gross002.resolution.credential.id}" : '缺少毛重'),
        check('样件二: 皮重 5kg 来自同一业务号 TARE-DOC-002-V1',
              tare002 && tare002.field.raw_value == '5' &&
                tare002.field.reference_refs['voucher'] == 'TARE-DOC-002-V1' &&
                tare002.field.business_number == 'BIZ-002',
              tare002 ? "voucher=#{tare002.field.reference_refs['voucher']} row=#{tare002.field.csv_row}" : '缺少皮重'),
        check('另一业务号 BIZ-003 同值皮重 5 不得配给 BIZ-002',
              biz003&.published? && biz003.net_value == '25' && tare003 &&
                tare003.field.reference_refs['voucher'] == 'TARE-DOC-003-V1' &&
                tare003.field.record_id != tare002&.field&.record_id &&
                tare003.field.csv_row != tare002&.field&.csv_row,
              "BIZ-003 tare record=#{tare003&.field&.record_id} voucher=#{tare003&.field.reference_refs['voucher']}"),
        check('缺换算凭据的 BIZ-004 不得发布净量',
              biz004 && !biz004.published? && biz004.net_value.nil? &&
                biz004.hold_reasons.any? { |reason| reason.include?('g→kg') || reason.include?('g') && reason.include?('换算') },
              "hold=#{biz004&.hold_reasons.join('；')}"),
        check('首跑真实 SmarterCSV 读取 4 个来件',
              result.ledger.smarter_csv_read_count == 4,
              "reads=#{result.ledger.smarter_csv_read_count}")
      ]
    end

    def stage2(result)
      biz001 = result.find('BIZ-001')
      biz002 = result.find('BIZ-002')
      pending_ignored = biz002&.ignored_dependencies&.find { |item| item['source_id'] == 'DOC-TARE-02-PENDING' }
      tare002 = participant(result, 'BIZ-002', 'tare')

      [
        check('第三方 4kg 皮重未签批时被登记为忽略依赖',
              pending_ignored && pending_ignored['raw_value'] == '4' &&
                pending_ignored['document_status'] == 'received_pending_approval',
              pending_ignored ? pending_ignored['reason'] : '未登记待批皮重'),
        check('无签批仍沿旧凭据: BIZ-002 净重保持 20 且血缘仍是 V1 5kg',
              biz002&.published? && biz002.net_value == '20' && tare002&.field.raw_value == '5' &&
                tare002.field.source_entry.id == 'DOC-TARE-001',
              "net=#{biz002&.net_value} tare_source=#{tare002&.field.source_entry.id} raw=#{tare002&.field.raw_value}"),
        check('BIZ-001 来源不动且判定复用',
              biz001&.net_value == '20' && biz001.reused == true &&
                participant(result, 'BIZ-001', 'net')&.field&.source_entry&.id == 'DOC-NET-001',
              "reused=#{biz001&.reused}"),
        check('增量跑只读取新增的待批来件 1 个，其余 4 个命中解析缓存',
              result.ledger.smarter_csv_read_count == 1 && result.ledger.cache_hits.size == 4,
              "reads=#{result.ledger.smarter_csv_read_count} cache_hits=#{result.ledger.cache_hits.size}"),
        check('待批件本身经 SmarterCSV 真实读取但不参与发布',
              result.ledger.smarter_csv_reads.any? { |read| read[:source_id] == 'DOC-TARE-02-PENDING' },
              result.ledger.smarter_csv_reads.map { |read| read[:source_id] }.inspect)
      ]
    end

    def stage3(result)
      biz001 = result.find('BIZ-001')
      biz002 = result.find('BIZ-002')
      biz003 = result.find('BIZ-003')
      tare002 = participant(result, 'BIZ-002', 'tare')
      gross002 = participant(result, 'BIZ-002', 'gross')
      change = result.changes.find { |item| item['business_number'] == 'BIZ-002' }
      old_chain = biz002&.superseded_chain&.find { |item| item['source_id'] == 'DOC-TARE-001' }

      [
        check('审批新版后 BIZ-002 净重改为 21（25−4）',
              biz002&.published? && biz002.net_value == '21',
              "net=#{biz002&.net_value} formula=#{biz002&.formula}"),
        check('BIZ-002 血缘一起改到已批准 TARE-V2 的 4kg 皮重',
              tare002 && tare002.field.raw_value == '4' &&
                tare002.field.source_entry.id == 'DOC-TARE-02-APPROVED' &&
                tare002.field.source_entry.version == 'TARE-V2' &&
                tare002.field.source_entry.status == 'approved',
              "tare=#{tare002 ? [tare002.field.source_entry.id, tare002.field.raw_value, tare002.field.source_entry.version].inspect : 'nil'}"),
        check('BIZ-002 毛重来源与换算不变（0.025 吨→25kg）',
              gross002 && gross002.to_h['normalized_value_kg'] == '25' &&
                gross002.resolution.credential.id == 'CV-T-KG-V1',
              gross002 ? gross002.resolution.credential.id : 'nil'),
        check('旧 V1 皮重 5kg 作为实际依赖保留在新版血缘链中',
              old_chain && old_chain['raw_value'] == '5' && old_chain['document_version'] == 'TARE-V1',
              old_chain ? old_chain.inspect : '旧链未保留'),
        check('变更记录写明 20→21 且归档旧报告依赖',
              change && change['previous_net_kg'] == '20' && change['current_net_kg'] == '21',
              change ? "#{change['previous_net_kg']}→#{change['current_net_kg']} #{change['reason']}" : '缺少变更记录'),
        check('第一条 BIZ-001 来源不动、数值仍 20 且复用',
              biz001&.net_value == '20' && biz001.reused == true &&
                participant(result, 'BIZ-001', 'net')&.field&.raw_value == '20',
              "net=#{biz001&.net_value} reused=#{biz001&.reused}"),
        check('BIZ-003 不受 BIZ-002 新版影响仍为 25 且复用',
              biz003&.net_value == '25' && biz003.reused == true,
              "net=#{biz003&.net_value} reused=#{biz003&.reused}"),
        check('本阶段仅真实读取新版皮重件 1 个，其余缓存命中',
              result.ledger.smarter_csv_read_count == 1 && result.ledger.cache_hits.size == 4,
              "reads=#{result.ledger.smarter_csv_read_count} hits=#{result.ledger.cache_hits.size}")
      ]
    end

    def stage4(result)
      biz001 = result.find('BIZ-001')
      biz002 = result.find('BIZ-002')
      biz003 = result.find('BIZ-003')
      biz004 = result.find('BIZ-004')
      gross004 = participant(result, 'BIZ-004', 'gross')
      change004 = result.changes.find { |item| item['business_number'] == 'BIZ-004' }

      [
        check('后续补入克→千克换算凭据后 BIZ-004 由待核转发布 25kg',
              biz004&.published? && biz004.net_value == '25' &&
                gross004 && gross004.resolution.credential.id == 'CV-G-KG-V1' &&
                gross004.to_h['normalized_value_kg'] == '30',
              "net=#{biz004&.net_value} gross=#{gross004 ? "#{gross004.field.raw_value}#{gross004.field.unit}→#{gross004.to_h['normalized_value_kg']} via #{gross004.resolution.credential.id}" : 'nil'}"),
        check('BIZ-001/BIZ-002/BIZ-003 已通过重量全部复用且数值不变',
              biz001.net_value == '20' && biz001.reused &&
                biz002.net_value == '21' && biz002.reused &&
                biz003.net_value == '25' && biz003.reused,
              "001=#{biz001.net_value}/#{biz001.reused} 002=#{biz002.net_value}/#{biz002.reused} 003=#{biz003.net_value}/#{biz003.reused}"),
        check('补换算凭据当跑零次 SmarterCSV 来件读取，5 个原文件全部缓存命中',
              result.ledger.smarter_csv_read_count == 0 && result.ledger.cache_hits.size == 5,
              "reads=#{result.ledger.smarter_csv_read_count} hits=#{result.ledger.cache_hits.size}"),
        check('新增换算凭据文件进入凭据台账',
              result.ledger.credential_files.any? { |file| file[:path].end_with?('conversion_later_g_to_kg.json') },
              result.ledger.credential_files.map { |file| file[:path] }.inspect),
        check('BIZ-004 待核→发布留有变更归档',
              change004 && change004['previous_status'] == 'held' && change004['current_status'] == 'published',
              change004 ? change004['reason'] : '缺少 BIZ-004 变更记录')
      ]
    end

    def column_swap(result)
      swap = result.column_resolutions.first
      biz01 = result.find('BIZ-CS-01')
      biz02 = result.find('BIZ-CS-02')
      gross01 = participant(result, 'BIZ-CS-01', 'gross')
      tare01 = participant(result, 'BIZ-CS-01', 'tare')

      [
        check('换列来件表头顺序确为供应商,业务单号,皮重_千克,毛重_吨',
              swap && swap.header_order == ['供应商', '业务单号', '皮重_千克', '毛重_吨'],
              swap&.header_order.inspect),
        check('按合同计量列别名语义定位毛重到第4列实际表头 毛重_吨（不依赖位置）',
              swap&.column_for('gross')&.dig(:actual_header) == '毛重_吨' &&
                swap.column_for('gross')[:position] == 4,
              swap&.column_for('gross').inspect),
        check('皮重定位到第3列实际表头 皮重_千克',
              swap&.column_for('tare')&.dig(:actual_header) == '皮重_千克' &&
                swap.column_for('tare')[:position] == 3,
              swap&.column_for('tare').inspect),
        check('换列件 BIZ-CS-01 仍核得 20kg（0.025t×1000−5）',
              biz01&.published? && biz01.net_value == '20' &&
                gross01&.to_h['normalized_value_kg'] == '25' &&
                tare01&.field.raw_value == '5',
              "net=#{biz01&.net_value} formula=#{biz01&.formula}"),
        check('换列件 BIZ-CS-02 核得 25.5kg（0.03t−4.5kg）',
              biz02&.published? && biz02.net_value == '25.5',
              "net=#{biz02&.net_value}"),
        check('核文件与来源由 SmarterCSV 真实读取生成',
              result.ledger.smarter_csv_read_count == 1 &&
                result.ledger.smarter_csv_reads.first[:engine] == 'SmarterCSV::Reader',
              result.ledger.smarter_csv_reads.inspect)
      ]
    end

    def new_unit_backfill(result)
      old = result.find('BIZ-BF-002')
      ok = result.find('BIZ-BF-OK')
      conflict = result.find('BIZ-BF-NEW')
      gross_old = participant(result, 'BIZ-BF-002', 'gross')

      [
        check('声明新版单位 UNIT-KG-2026-V2 的回填件中旧交易 BIZ-BF-002 仍按合同实际单位吨与 CV-T-KG-V1 换算',
              old&.published? && old.net_value == '20' &&
                gross_old && gross_old.field.unit == 't' &&
                gross_old.resolution.credential.id == 'CV-T-KG-V1' &&
                gross_old.to_h['normalized_value_kg'] == '25',
              "net=#{old&.net_value} gross=#{gross_old ? "#{gross_old.field.raw_value}#{gross_old.field.unit} via #{gross_old.resolution.credential.id}" : 'nil'}"),
        check('回填旧交易保留原始凭证号与原版次来源',
              gross_old && gross_old.field.reference_refs['original_voucher'] == 'GROSS-DOC-002' &&
                gross_old.field.reference_refs['original_version'] == 'V1',
              gross_old&.field&.reference_refs.inspect),
        check('新版单位声明被记录但不覆盖合同实际单位',
              gross_old && gross_old.field.declared_unit_version == 'UNIT-KG-2026-V2',
              gross_old&.field&.declared_unit_version),
        check('另一回填旧交易 BIZ-BF-OK 核得 25kg',
              ok&.published? && ok.net_value == '25',
              "net=#{ok&.net_value}"),
        check('新版单位换算凭据仅待批时 BIZ-BF-NEW 待核且不发布',
              conflict && !conflict.published? && conflict.net_value.nil? &&
                conflict.hold_reasons.any? { |reason| reason.include?('CV-T2026-KG-DECL') || reason.include?('未签批') || reason.include?('换算') },
              "hold=#{conflict&.hold_reasons.join('；')}")
      ]
    end
  end

  module Demo
    module_function

    def default_package_dir
      File.expand_path('../../weight_lineage_task', __dir__)
    end

    def run(package_dir: default_package_dir, work_dir: nil, evidence_dir: nil,
           keep_work: false, io: $stdout)
      package_dir = File.expand_path(package_dir)
      work_dir ||= File.join(package_dir, '.work', 'task')
      evidence_dir ||= File.join(package_dir, 'evidence')

      FileUtils.rm_rf(work_dir)
      FileUtils.mkdir_p(work_dir)
      FileUtils.cp_r(File.join(package_dir, 'sources'), File.join(work_dir, 'sources'))

      main_out = File.join(evidence_dir, 'main')
      FileUtils.rm_rf(main_out)
      FileUtils.mkdir_p(main_out)
      contracts_archive = File.join(main_out, 'stage_contracts')
      FileUtils.mkdir_p(contracts_archive)

      stage_reports = []
      stages = %w[stage1_baseline stage2_pending_amendment stage3_approved_v2 stage4_add_conversion]
      stages.each do |stage|
        contract_source = File.join(package_dir, 'contracts', "#{stage}.json")
        contract_work = File.join(work_dir, 'contract.json')
        FileUtils.cp(contract_source, contract_work)
        FileUtils.cp(contract_source, File.join(contracts_archive, "#{stage}.contract.json"))

        result = Engine.new(task_dir: work_dir, out_dir: main_out, label: stage).run
        checks = ScenarioChecks.evaluate_stage(stage, result)
        File.write(
          File.join(main_out, 'runs', stage, 'scenario_checks.json'),
          JSON.pretty_generate(checks)
        )
        stage_reports << summarize_stage(checks, result, io)
      end

      case_reports = []
      %w[column_swap new_unit_backfill].each do |case_name|
        case_dir = File.join(package_dir, 'cases', case_name)
        case_out = File.join(evidence_dir, 'cases', case_name)
        FileUtils.rm_rf(case_out)
        FileUtils.mkdir_p(case_out)

        result = Engine.new(task_dir: case_dir, out_dir: case_out, label: "case_#{case_name}").run
        checks = ScenarioChecks.evaluate_case(case_name, result)
        File.write(
          File.join(case_out, 'runs', "case_#{case_name}", 'scenario_checks.json'),
          JSON.pretty_generate(checks)
        )
        case_reports << summarize_case(checks, result, io)
      end

      index = build_index(evidence_dir, stage_reports, case_reports)
      File.write(File.join(evidence_dir, 'evidence_index.json'), JSON.pretty_generate(index))

      FileUtils.rm_rf(File.dirname(work_dir)) unless keep_work

      io.puts ''
      io.puts "证据总册: #{File.join(evidence_dir, 'evidence_index.json')}"
      index
    end

    def summarize_stage(checks, result, io)
      passed = checks[:all_passed]
      io.puts "[#{checks[:stage]}] #{passed ? 'PASS' : 'FAIL'} " \
               "reads=#{result.ledger.smarter_csv_read_count} cache=#{result.ledger.cache_hits.size} " \
               "published=#{result.published.map { |d| "#{d.business_number}:#{d.net_value}" }.join(',')}"
      checks[:checks].each { |check| io.puts "    #{check[:passed] ? '✓' : '✗'} #{check[:name]} — #{check[:detail]}" } unless passed
      {
        stage: checks[:stage],
        all_passed: passed,
        check_count: checks[:checks].size,
        failed_checks: checks[:checks].reject { |check| check[:passed] }.map { |check| check[:name] },
        smarter_csv_reads: result.ledger.smarter_csv_read_count,
        cache_hits: result.ledger.cache_hits.size,
        published: result.published.map { |d| { business_number: d.business_number, net_kg: d.net_value, reused: d.reused } },
        held: result.held.map { |d| { business_number: d.business_number, reasons: d.hold_reasons } }
      }
    end

    def summarize_case(checks, result, io)
      passed = checks[:all_passed]
      io.puts "[case:#{checks[:case]}] #{passed ? 'PASS' : 'FAIL'} " \
               "published=#{result.published.map { |d| "#{d.business_number}:#{d.net_value}" }.join(',')}"
      checks[:checks].each { |check| io.puts "    #{check[:passed] ? '✓' : '✗'} #{check[:name]} — #{check[:detail]}" } unless passed
      {
        case: checks[:case],
        all_passed: passed,
        check_count: checks[:checks].size,
        failed_checks: checks[:checks].reject { |check| check[:passed] }.map { |check| check[:name] },
        published: result.published.map { |d| { business_number: d.business_number, net_kg: d.net_value } },
        held: result.held.map { |d| { business_number: d.business_number, reasons: d.hold_reasons } }
      }
    end

    def build_index(evidence_dir, stage_reports, case_reports)
      artifacts = Dir.glob(File.join(evidence_dir, '**', '*')).select { |path| File.file?(path) }.map do |path|
        {
          path: path.sub("#{evidence_dir}#{File::SEPARATOR}", ''),
          sha256: Digest::SHA256.file(path).hexdigest,
          bytes: File.size(path)
        }
      end.sort_by { |artifact| artifact[:path] }

      {
        task_id: 'GSB1109-PERSONAL-63004',
        credential: '净重反查原字段血缘凭据（SmarterCSV 真实收发）',
        generated_at: Time.now.utc.iso8601,
        overall_passed: (stage_reports + case_reports).all? { |report| report[:all_passed] },
        stages: stage_reports,
        cases: case_reports,
        artifacts: artifacts
      }
    end
  end
end
