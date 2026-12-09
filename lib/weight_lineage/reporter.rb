# frozen_string_literal: true

require 'json'
require 'digest'
require 'fileutils'
require 'pathname'
require 'smarter_csv'

module WeightLineage
  class Reporter
    DOWNSTREAM_HEADERS = %w[
      业务号 供应商 下游净重(千克) 净量依据 发布状态 凭据编号 血缘类型 参与原值数 备注
    ].freeze

    FIELD_HEADERS = %w[
      业务号 发布状态 成品净重(千克) 结果类型 参与角色 来源单据 来源文件 CSV行
      实际表头 原值 原单位 单据版次 单据状态 签订批准时间 批次 换算凭据 换算版次
      换算系数 换算后千克 参与指纹
    ].freeze

    RECON_HEADERS = %w[
      业务号 发布状态 净量依据 成品净重(千克) 净量公式
      原净重原值 原净重单位 毛重原值 毛重单位 毛重换算凭据 毛重换算后千克
      皮重原值 皮重单位 皮重换算凭据 皮重换算后千克 列解析 备注
    ].freeze

    def initialize(result)
      @result = result
      @run_dir = File.join(result.out_dir, 'runs', result.label)
      @current_dir = File.join(result.out_dir, 'current')
      FileUtils.mkdir_p(@run_dir)
      FileUtils.mkdir_p(@current_dir)
    end

    def write!
      written = {}
      written['downstream_net_list.csv'] = write_downstream
      written['lineage_fields.csv'] = write_fields
      written['reconciliation.csv'] = write_reconciliation
      written['lineage_credential.json'] = write_credential
      written['source_provenance.json'] = write_provenance
      written['manifest.json'] = write_manifest(written)

      written.each do |name, path|
        FileUtils.cp(path, File.join(@current_dir, name))
      end

      written.transform_values { |path| relative_to_out(path) }
    end

    private

    def write_downstream
      path = File.join(@run_dir, 'downstream_net_list.csv')
      SmarterCSV.generate(path, headers: DOWNSTREAM_HEADERS, verbose: :quiet) do |csv|
        @result.determinations.sort_by(&:business_number).each do |determination|
          csv << {
            '业务号' => determination.business_number,
            '供应商' => supplier_display(determination.supplier),
            '下游净重(千克)' => determination.net_value || '',
            '净量依据' => determination.basis ? determination.basis_label : '无有效依据',
            '发布状态' => determination.status_label,
            '凭据编号' => determination.credential_id,
            '血缘类型' => lineage_kind(determination),
            '参与原值数' => determination.participants.size,
            '备注' => remarks(determination)
          }
        end
      end
      path
    end

    def write_fields
      path = File.join(@run_dir, 'lineage_fields.csv')
      SmarterCSV.generate(path, headers: FIELD_HEADERS, verbose: :quiet) do |csv|
        @result.determinations.sort_by(&:business_number).each do |determination|
          determination.participants.each do |participant|
            csv << field_row(determination, participant)
          end
        end
      end
      path
    end

    def field_row(determination, participant)
      field = participant.field
      conversion = participant.resolution.trace
      time_value = field.source_entry.approved_at || field.source_entry.signed_at
      {
        '业务号' => determination.business_number,
        '发布状态' => determination.status_label,
        '成品净重(千克)' => determination.net_value || '',
        '结果类型' => determination.basis == 'signed_original_net' ? '原样直传(已签原净重)' : '计算结果(毛皮重核净)',
        '参与角色' => role_label(field.role),
        '来源单据' => field.source_entry.id,
        '来源文件' => field.source_entry.path,
        'CSV行' => field.csv_row,
        '实际表头' => field.actual_header,
        '原值' => field.raw_value,
        '原单位' => field.unit,
        '单据版次' => field.source_entry.version,
        '单据状态' => field.source_entry.status,
        '签订批准时间' => time_value.to_s,
        '批次' => field.source_entry.batch_id || '',
        '换算凭据' => conversion['id'],
        '换算版次' => conversion['version'],
        '换算系数' => conversion['factor'],
        '换算后千克' => participant.to_h['normalized_value_kg'],
        '参与指纹' => participant.fingerprint
      }
    end

    def write_reconciliation
      path = File.join(@run_dir, 'reconciliation.csv')
      SmarterCSV.generate(path, headers: RECON_HEADERS, verbose: :quiet) do |csv|
        @result.determinations.sort_by(&:business_number).each do |determination|
          csv << recon_row(determination)
        end
      end
      path
    end

    def recon_row(determination)
      by_role = determination.participants.group_by { |participant| participant.field.role }
      net_participant = by_role['net']&.first
      gross_participant = by_role['gross']&.first
      tare_participant = by_role['tare']&.first
      resolution_note = @result.column_resolutions
                              .find { |resolution| resolution.business_number_header }
      {
        '业务号' => determination.business_number,
        '发布状态' => determination.status_label,
        '净量依据' => determination.basis ? determination.basis_label : '待核',
        '成品净重(千克)' => determination.net_value || '',
        '净量公式' => determination.formula || determination.hold_reasons.join('；'),
        '原净重原值' => net_participant ? net_participant.field.raw_value : '',
        '原净重单位' => net_participant ? net_participant.field.unit : '',
        '毛重原值' => gross_participant ? gross_participant.field.raw_value : '',
        '毛重单位' => gross_participant ? gross_participant.field.unit : '',
        '毛重换算凭据' => gross_participant ? conversion_label(gross_participant) : '',
        '毛重换算后千克' => gross_participant ? gross_participant.to_h['normalized_value_kg'] : '',
        '皮重原值' => tare_participant ? tare_participant.field.raw_value : '',
        '皮重单位' => tare_participant ? tare_participant.field.unit : '',
        '皮重换算凭据' => tare_participant ? conversion_label(tare_participant) : '',
        '皮重换算后千克' => tare_participant ? tare_participant.to_h['normalized_value_kg'] : '',
        '列解析' => column_trace(determination),
        '备注' => remarks(determination)
      }
    end

    def write_credential
      path = File.join(@run_dir, 'lineage_credential.json')
      credential = {
        credential_type: 'WeightNetLineageCredential',
        credential_schema: 'weight_lineage_credential/1',
        task_id: @result.contract.raw['task_id'],
        contract_id: @result.contract.contract_id,
        contract_fingerprint: @result.contract.fingerprint,
        run_label: @result.label,
        generated_at: @result.generated_at,
        engine: {
          library: 'WeightLineage',
          library_version: WeightLineage::VERSION,
          ruby: RUBY_VERSION,
          smarter_csv: SmarterCSV::VERSION,
          io: 'SmarterCSV::Reader 真实收件 + SmarterCSV.generate 真实出件'
        },
        supplier: @result.contract.supplier,
        unified_unit: @result.contract.unified_unit,
        rules: [
          '已签原净重存在时以该原值为主并原样直传血缘',
          '无已签原净重时仅采用同一业务号且已签批的有效毛重与皮重',
          '毛皮重分别按已批准换算版换到统一单位后核净',
          '后来独立批的同版本等值原件重复可追，互不相容则待核',
          '换算无法证实或皮重无效时不发布净量',
          '业务号必须一致；字段名与数值相似不构成依赖'
        ],
        io_ledger: @result.ledger.to_h,
        column_resolutions: @result.column_resolutions.map(&:to_h),
        determinations: @result.determinations.map(&:to_h),
        run_changes: @result.changes,
        preserved_history: @result.state.history,
        invariants: invariant_report
      }
      File.write(path, JSON.pretty_generate(credential))
      path
    end

    def write_provenance
      path = File.join(@run_dir, 'source_provenance.json')
      sources = @result.source_reports.map do |report|
        entry = report[:entry]
        parsed = report[:parsed]
        {
          source_id: entry.id,
          contract_path: entry.path,
          absolute_path: File.join(@result.task_dir, entry.path),
          kind: entry.kind,
          status: entry.status,
          version: entry.version,
          batch_id: entry.batch_id,
          sha256: parsed.digest,
          read_engine: 'SmarterCSV::Reader',
          read_from_cache: parsed.from_cache,
          data_row_count: parsed.rows.size,
          header_order_as_received: parsed.headers,
          raw_header_line: parsed.raw_header,
          column_resolution: report[:resolution].to_h
        }
      end
      payload = {
        generated_at: @result.generated_at,
        task_dir: @result.task_dir,
        sources: sources,
        credential_files: @result.ledger.credential_files
      }
      File.write(path, JSON.pretty_generate(payload))
      path
    end

    def write_manifest(written)
      path = File.join(@run_dir, 'manifest.json')
      payload = {
        label: @result.label,
        generated_at: @result.generated_at,
        contract_id: @result.contract.contract_id,
        contract_fingerprint: @result.contract.fingerprint,
        io: @result.ledger.to_h,
        reused_determinations: @result.determinations.select(&:reused).map do |d|
          { business_number: d.business_number, credential_id: d.credential_id,
            fingerprint: d.fingerprint, net_kg: d.net_value }
        end,
        computed_determinations: @result.determinations.reject(&:reused).map do |d|
          { business_number: d.business_number, status: d.status, net_kg: d.net_value,
            fingerprint: d.fingerprint }
        end,
        changes: @result.changes,
        outputs: written.transform_values { |output_path| artifact_info(output_path) },
        state_file: File.join(@result.out_dir, 'state.json')
      }
      File.write(path, JSON.pretty_generate(payload))
      path
    end

    def invariant_report
      items = []
      @result.determinations.each do |determination|
        if determination.published?
          items << {
            business_number: determination.business_number,
            name: 'published_has_traceable_participants',
            passed: determination.participants.any?,
            detail: "参与原值字段 #{determination.participants.size} 个，均可回到文件/行/表头/版次"
          }
          expected_roles = determination.basis == 'signed_original_net' ? %w[net] : %w[gross tare]
          actual_roles = determination.participants.map { |p| p.field.role }.uniq.sort
          items << {
            business_number: determination.business_number,
            name: 'required_roles_present',
            passed: expected_roles.sort == actual_roles,
            detail: "期望 #{expected_roles.join('+')}，实际 #{actual_roles.join('+')}"
          }
          items << {
            business_number: determination.business_number,
            name: 'every_participant_has_version_and_source',
            passed: determination.participants.all? do |participant|
              participant.field.source_entry.path &&
                participant.field.actual_header &&
                participant.field.source_entry.version &&
                participant.resolution.credential.id
            end,
            detail: '来源文件、实际表头、CSV行、单据版次、换算凭据齐备'
          }
        else
          items << {
            business_number: determination.business_number,
            name: 'held_weight_not_published',
            passed: determination.net_value.nil?,
            detail: determination.hold_reasons.join('；')
          }
        end
      end
      {
        all_passed: items.all? { |item| item[:passed] },
        checks: items
      }
    end

    def supplier_display(supplier)
      [supplier['code'], supplier['name']].compact.reject { |value| value.to_s.empty? }.join(' ')
    end

    def lineage_kind(determination)
      case determination.basis
      when 'signed_original_net' then '原样直传-已签原净重'
      when 'gross_minus_tare' then '计算-毛皮重核净'
      else '未发布'
      end
    end

    def role_label(role)
      { 'net' => '净重(已签原值)', 'gross' => '毛重', 'tare' => '皮重' }[role] || role
    end

    def conversion_label(participant)
      conversion = participant.resolution.trace
      "#{conversion['id']}@#{conversion['version']}×#{conversion['factor']}"
    end

    def column_trace(determination)
      traces = determination.participants.map do |participant|
        field = participant.field
        "#{role_label(field.role)}→#{field.source_entry.id}:#{field.actual_header}" \
          "(第#{field.header_position}列/CSV第#{field.csv_row}行)"
      end
      traces.uniq.join('；')
    end

    def remarks(determination)
      notes = []
      notes.concat(determination.hold_reasons)
      notes.concat(determination.warnings)
      if determination.reused
        notes << '沿用上一报告已通过依赖与缓存原值（未再次读取来件）'
      end
      if determination.superseded_chain.any?
        notes << "保留 #{determination.superseded_chain.size} 条旧版实际依赖"
      end
      if determination.ignored_dependencies.any?
        notes << "忽略 #{determination.ignored_dependencies.size} 条未签批依赖"
      end
      notes.join('；')
    end

    def artifact_info(path)
      {
        path: relative_to_out(path),
        sha256: Digest::SHA256.file(path).hexdigest,
        bytes: File.size(path)
      }
    end

    def relative_to_out(path)
      Pathname.new(path).relative_path_from(Pathname.new(@result.out_dir)).to_s
    rescue ArgumentError
      path
    end
  end
end
