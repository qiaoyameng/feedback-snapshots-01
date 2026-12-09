# frozen_string_literal: true

require 'set'
require_relative 'contract'
require_relative 'conversion'
require_relative 'csv_source'
require_relative 'state'
require_relative 'model'
require_relative 'reporter'

module WeightLineage
  class RunResult
    attr_reader :label, :task_dir, :out_dir, :contract, :state, :ledger, :registry,
                :determinations, :column_resolutions, :source_reports, :changes,
                :generated_at, :outputs, :blank_business_rows

    def initialize(attributes)
      @label = attributes[:label]
      @task_dir = attributes[:task_dir]
      @out_dir = attributes[:out_dir]
      @contract = attributes[:contract]
      @state = attributes[:state]
      @ledger = attributes[:ledger]
      @registry = attributes[:registry]
      @determinations = attributes[:determinations]
      @column_resolutions = attributes[:column_resolutions]
      @source_reports = attributes[:source_reports]
      @changes = attributes[:changes] || []
      @generated_at = Time.now.utc.iso8601
      @outputs = attributes[:outputs] || {}
      @blank_business_rows = attributes[:blank_business_rows] || 0
    end

    def find(business_number)
      determinations.find { |determination| determination.business_number == business_number }
    end

    def published
      determinations.select(&:published?)
    end

    def held
      determinations.reject(&:published?)
    end

    def to_h
      {
        label: label,
        generated_at: generated_at,
        task_dir: task_dir,
        out_dir: out_dir,
        contract_id: contract.contract_id,
        contract_fingerprint: contract.fingerprint,
        supplier: contract.supplier,
        unified_unit: contract.unified_unit,
        io: ledger.to_h,
        blank_business_rows: blank_business_rows,
        determinations: determinations.map(&:to_h),
        changes: changes,
        column_resolutions: column_resolutions.map(&:to_h),
        outputs: outputs
      }
    end
  end

  class Engine
    POLICY_VERSION = 'weight_lineage_policy/1'

    attr_reader :task_dir, :out_dir, :label, :contract_name

    def initialize(task_dir:, out_dir:, label: 'run', contract_name: 'contract.json')
      @task_dir = task_dir
      @out_dir = out_dir
      @label = label
      @contract_name = contract_name
    end

    def run
      contract = Contract.load(task_dir, contract_name)
      state = RunState.new(out_dir)
      ledger = ReadLedger.new(label)
      repository = CsvRepository.new(task_dir, state, ledger)
      registry = ConversionRegistry.from_task(task_dir, contract, ledger, state)

      source_reports = []
      records = []
      blank_business_rows = 0

      contract.sources.each do |entry|
        parsed = repository.read(entry)
        resolution = contract.resolve_columns(parsed.headers, entry)
        source_reports << {
          entry: entry,
          parsed: parsed,
          resolution: resolution
        }

        parsed.row_with_line_numbers.each do |row, csv_row|
          business_number = extract_business_number(row, resolution)
          if business_number.nil? || business_number.empty?
            blank_business_rows += 1
            ledger.note("#{entry.id} 第#{csv_row}行缺少业务号，已跳过")
            next
          end

          supplier_raw = resolution.supplier_header ? row[resolution.supplier_header].to_s : ''
          entry.roles.each do |role|
            column = resolution.column_for(role)
            raw_value = row[column[:actual_header]]
            records << FieldRecord.new(
              business_number: business_number,
              supplier_raw: supplier_raw,
              role: role,
              raw_value: raw_value.to_s,
              unit: entry.unit_for(role, row),
              source_entry: entry,
              source_digest: parsed.digest,
              csv_row: csv_row,
              actual_header: column[:actual_header],
              header_position: column[:position],
              declared_unit_version: entry.declared_unit_version,
              reference_refs: entry.reference_values(row),
              row: row
            )
          end
        end
      end

      in_scope_records = records.select { |record| contract.supplier_matches?(record.supplier_raw) }
      out_of_scope = records.size - in_scope_records.size
      ledger.note("供应商范围外字段记录 #{out_of_scope} 条，不进入本合同净量") if out_of_scope.positive?

      business_numbers = in_scope_records.map(&:business_number).uniq.sort
      determinations = business_numbers.map do |business_number|
        determine_for(business_number, in_scope_records, contract, registry, state, ledger)
      end

      result = RunResult.new(
        label: label,
        task_dir: task_dir,
        out_dir: out_dir,
        contract: contract,
        state: state,
        ledger: ledger,
        registry: registry,
        determinations: determinations,
        column_resolutions: source_reports.map { |report| report[:resolution] },
        source_reports: source_reports,
        changes: determinations.flat_map(&:changes),
        blank_business_rows: blank_business_rows
      )

      reporter = Reporter.new(result)
      outputs = reporter.write!
      result.instance_variable_set(:@outputs, outputs)

      state.record_run(
        label: label,
        generated_at: result.generated_at,
        smarter_csv_read_count: ledger.smarter_csv_read_count,
        cache_hit_count: ledger.cache_hits.size,
        published: result.published.map { |d| [d.business_number, d.net_value, d.reused] },
        held: result.held.map(&:business_number),
        changes: result.changes
      )
      state.save!

      result
    end

    private

    def extract_business_number(row, resolution)
      header = resolution.business_number_header
      return nil unless header && row.key?(header)

      value = row[header]
      value.nil? ? nil : value.to_s.strip
    end

    def determine_for(business_number, records, contract, registry, state, ledger)
      key = "#{contract.contract_id}::#{business_number}"
      determination = Determination.new(
        key: key,
        contract_id: contract.contract_id,
        business_number: business_number,
        supplier: {
          'code' => contract.supplier['code'],
          'name' => contract.supplier['name'],
          'aliases' => contract.supplier_names
        },
        last_seen_label: label
      )

      fields = records.select { |record| record.business_number == business_number }
      usable_fields = fields.select { |record| record.source_entry.usable? }
      unusable_fields = fields.reject { |record| record.source_entry.usable? }
      determination.ignored_dependencies = unusable_fields.map { |record| ignored_ref(record) }

      net_fields = usable_fields.select { |record| record.role == 'net' }

      if net_fields.any?
        build_from_signed_net(determination, net_fields, fields, contract, registry)
      else
        build_from_gross_tare(determination, usable_fields, contract, registry)
      end

      determination.fingerprint = fingerprint_for(determination)
      apply_reuse(determination, state)
      determination
    end

    def build_from_signed_net(determination, net_fields, all_fields, contract, registry)
      selection = select_effective(net_fields, registry)
      if selection[:conflict]
        mark_held(determination, [conflict_message('已签原净重', selection[:conflict])])
        determination.superseded_chain = supersession_refs(selection[:superseded])
        return
      end

      primary = selection[:primary]
      unless primary.valid_number?
        mark_held(determination, ["已签原净重不是有效非负数值: #{primary.raw_value.inspect}"])
        return
      end

      begin
        resolution = registry.resolve(primary.unit, contract.unified_unit)
        normalized = resolution.normalize(primary.raw_value)
      rescue UnverifiableConversionError => e
        mark_held(determination, [e.message])
        return
      end

      participants = selection[:effective].map do |field|
        field_resolution = registry.resolve(field.unit, contract.unified_unit)
        Participant.new(field, field_resolution, field_resolution.normalize(field.raw_value), 'signed_net')
      end

      determination.status = 'published'
      determination.basis = 'signed_original_net'
      determination.net_value = DecimalHelper.format(normalized)
      determination.unit = contract.unified_unit
      determination.participants = participants
      determination.duplicates = duplicate_refs(selection[:duplicates])
      determination.superseded_chain = supersession_refs(selection[:superseded])
      determination.formula = signed_net_formula(primary, resolution, normalized, contract)

      attach_cross_check(determination, all_fields, contract, registry)
    rescue UnverifiableConversionError => e
      mark_held(determination, [e.message])
    end

    def build_from_gross_tare(determination, usable_fields, contract, registry)
      gross_fields = usable_fields.select { |record| record.role == 'gross' }
      tare_fields = usable_fields.select { |record| record.role == 'tare' }

      missing = []
      missing << '有效毛重' if gross_fields.empty?
      missing << '有效皮重' if tare_fields.empty?
      if missing.any?
        mark_held(determination, ["同一业务号缺少#{missing.join('、')}，无法按毛皮重核净"])
        return
      end

      gross_selection = select_effective(gross_fields, registry)
      tare_selection = select_effective(tare_fields, registry)

      conflicts = []
      conflicts << conflict_message('毛重依赖', gross_selection[:conflict]) if gross_selection[:conflict]
      conflicts << conflict_message('皮重依赖', tare_selection[:conflict]) if tare_selection[:conflict]
      if conflicts.any?
        mark_held(determination, conflicts)
        determination.superseded_chain =
          supersession_refs(gross_selection[:superseded]) +
          supersession_refs(tare_selection[:superseded])
        return
      end

      gross_primary = gross_selection[:primary]
      tare_primary = tare_selection[:primary]

      invalid = []
      invalid << "毛重值无效(#{gross_primary.raw_value.inspect})" unless gross_primary.valid_number?
      invalid << "皮重值无效(#{tare_primary.raw_value.inspect})" unless tare_primary.valid_number?
      if invalid.any?
        mark_held(determination, invalid)
        return
      end

      begin
        gross_resolution = registry.resolve(gross_primary.unit, contract.unified_unit)
        tare_resolution = registry.resolve(tare_primary.unit, contract.unified_unit)
        gross_kg = gross_resolution.normalize(gross_primary.raw_value)
        tare_kg = tare_resolution.normalize(tare_primary.raw_value)
      rescue UnverifiableConversionError => e
        mark_held(determination, [e.message])
        return
      end

      if tare_kg > gross_kg
        mark_held(determination, [
          "无效皮重: 皮重换算后 #{DecimalHelper.format(tare_kg)}kg 大于毛重 " \
          "#{DecimalHelper.format(gross_kg)}kg（#{tare_primary.source_entry.id}）"
        ])
        return
      end

      net_kg = gross_kg - tare_kg

      gross_participants = gross_selection[:effective].map do |field|
        resolution = registry.resolve(field.unit, contract.unified_unit)
        Participant.new(field, resolution, resolution.normalize(field.raw_value), 'gross')
      end
      tare_participants = tare_selection[:effective].map do |field|
        resolution = registry.resolve(field.unit, contract.unified_unit)
        Participant.new(field, resolution, resolution.normalize(field.raw_value), 'tare')
      end

      determination.status = 'published'
      determination.basis = 'gross_minus_tare'
      determination.net_value = DecimalHelper.format(net_kg)
      determination.unit = contract.unified_unit
      determination.participants = gross_participants + tare_participants
      determination.duplicates =
        duplicate_refs(gross_selection[:duplicates]) + duplicate_refs(tare_selection[:duplicates])
      determination.superseded_chain =
        supersession_refs(gross_selection[:superseded]) +
        supersession_refs(tare_selection[:superseded])
      determination.formula = computed_formula(
        gross_primary, gross_resolution, gross_kg,
        tare_primary, tare_resolution, tare_kg, net_kg, contract
      )
    end

    def select_effective(fields, registry)
      superseded_source_ids = Set.new
      fields.each do |field|
        target_id = field.source_entry.supersedes
        next unless target_id

        if fields.any? { |candidate| candidate.source_entry.id == target_id }
          superseded_source_ids.add(target_id)
        end
      end

      superseded = fields.select { |field| superseded_source_ids.include?(field.source_entry.id) }
      current = fields.reject { |field| superseded_source_ids.include?(field.source_entry.id) }

      by_chain = current.group_by { |field| field.source_entry.chain }
      effective = []
      by_chain.each_value do |chain_fields|
        best_entry = chain_fields.map(&:source_entry).max_by do |entry|
          [entry.sequence.to_i, entry.approved_at.to_s, entry.signed_at.to_s, entry.id]
        end
        effective.concat(chain_fields.reject { |field| field.source_entry.id != best_entry.id })
      end

      if effective.any? { |field| field.numeric_value.nil? }
        return {
          primary: effective.first,
          effective: effective,
          duplicates: effective.drop(1),
          superseded: superseded,
          conflict: nil,
          invalid_number: true
        }
      end

      normalized = effective.map do |field|
        resolution = registry.resolve(field.unit, ConversionCredential.normalize_unit('kg'))
        [field, resolution.normalize(field.raw_value), resolution, nil]
      rescue UnverifiableConversionError => e
        [field, nil, nil, e.message]
      end

      unverifiable = normalized.select { |_field, value, _resolution, _error| value.nil? }
      if unverifiable.any?
        error_message = unverifiable.map { |_field, _value, _resolution, error| error }.compact.first
        return {
          primary: effective.first,
          effective: effective,
          duplicates: effective.drop(1),
          superseded: superseded,
          conflict: {
            type: 'unverifiable_conversion_in_chain',
            message: error_message,
            fields: unverifiable.map { |field, _v, _r, _e| field.record_id }
          }
        }
      end

      values = normalized.map { |_field, value, _resolution, _error| value }
      equivalent = values.all? { |value| value == values.first }
      if equivalent
        {
          primary: normalized.first[0],
          effective: effective,
          duplicates: effective.drop(1),
          superseded: superseded,
          conflict: nil
        }
      else
        {
          primary: normalized.first[0],
          effective: effective,
          duplicates: [],
          superseded: superseded,
          conflict: {
            type: 'incompatible_independent_originals',
            normalized_values_kg: normalized.map do |field, value, _resolution, _error|
              { record_id: field.record_id, source_id: field.source_entry.id,
                raw_value: field.raw_value, unit: field.unit,
                normalized_kg: DecimalHelper.format(value),
                batch_id: field.source_entry.batch_id,
                version: field.source_entry.version }
            end
          }
        }
      end
    end

    def attach_cross_check(determination, all_fields, contract, registry)
      gross = all_fields.select { |record| record.role == 'gross' && record.source_entry.usable? }
      tare = all_fields.select { |record| record.role == 'tare' && record.source_entry.usable? }
      return if gross.empty? || tare.empty?

      gross_primary = gross.first
      tare_primary = tare.first
      gross_kg = registry.resolve(gross_primary.unit, contract.unified_unit).normalize(gross_primary.raw_value)
      tare_kg = registry.resolve(tare_primary.unit, contract.unified_unit).normalize(tare_primary.raw_value)
      computed = gross_kg - tare_kg
      signed = DecimalHelper.parse(determination.net_value)
      match = computed == signed
      determination.cross_check = {
        computed_net_kg: DecimalHelper.format(computed),
        signed_net_kg: determination.net_value,
        match: match,
        note: match ? '已签原净重与同业务号毛皮重核净一致' : '已签原净重为主，但毛皮重核净不一致，保留差异待业务复核'
      }
      determination.warnings << determination.cross_check[:note] unless match
    rescue UnverifiableConversionError
      determination.cross_check = { match: false, note: '毛皮重换算凭据不足，未完成交叉核净' }
    end

    def mark_held(determination, reasons)
      determination.status = 'held'
      determination.basis = nil
      determination.net_value = nil
      determination.participants = []
      determination.hold_reasons = reasons
    end

    def conflict_message(scope, conflict)
      return "#{scope}存在互不相容的独立批原件: #{conflict.inspect}" if conflict[:type] == 'incompatible_independent_originals'
      conflict[:message] || "#{scope}换算或原件冲突无法证实: #{conflict.inspect}"
    end

    def ignored_ref(record)
      {
        'record_id' => record.record_id,
        'business_number' => record.business_number,
        'role' => record.role,
        'source_id' => record.source_entry.id,
        'source_path' => record.source_entry.path,
        'csv_row' => record.csv_row,
        'actual_header' => record.actual_header,
        'raw_value' => record.raw_value,
        'unit' => record.unit,
        'document_version' => record.source_entry.version,
        'document_status' => record.source_entry.status,
        'batch_id' => record.source_entry.batch_id,
        'reason' => "依赖单据状态为 #{record.source_entry.status}，尚未签批，不能作为净量依据"
      }
    end

    def duplicate_refs(fields)
      fields.map do |field|
        {
          'record_id' => field.record_id,
          'source_id' => field.source_entry.id,
          'source_path' => field.source_entry.path,
          'csv_row' => field.csv_row,
          'actual_header' => field.actual_header,
          'raw_value' => field.raw_value,
          'unit' => field.unit,
          'document_version' => field.source_entry.version,
          'batch_id' => field.source_entry.batch_id,
          'trace_note' => '同版本等值原件重复，两份原件均可反查'
        }
      end
    end

    def supersession_refs(fields)
      fields.map do |field|
        {
          'record_id' => field.record_id,
          'source_id' => field.source_entry.id,
          'source_path' => field.source_entry.path,
          'csv_row' => field.csv_row,
          'actual_header' => field.actual_header,
          'raw_value' => field.raw_value,
          'unit' => field.unit,
          'document_version' => field.source_entry.version,
          'document_status' => field.source_entry.status,
          'batch_id' => field.source_entry.batch_id,
          'superseded_by' => nil,
          'trace_note' => '旧版实际依赖，已被审批确认的新版替代，仍保留血缘'
        }
      end
    end

    def signed_net_formula(field, resolution, normalized, contract)
      raw = "#{field.raw_value} #{field.unit}"
      if resolution.identity
        "已签原净重 #{raw} 即统一单位 #{contract.unified_unit}，按原值发布为主"
      else
        "已签原净重 #{raw} × #{DecimalHelper.format(resolution.factor)} " \
          "(#{resolution.credential.id} #{resolution.credential.version}) = " \
          "#{DecimalHelper.format(normalized)} #{contract.unified_unit}，以已签原值为主"
      end
    end

    def computed_formula(gross_field, gross_resolution, gross_kg, tare_field, tare_resolution,
                        tare_kg, net_kg, contract)
      gross_conversion =
        if gross_resolution.identity
          "同单位直取 #{gross_field.raw_value}#{gross_field.unit}"
        else
          "#{gross_field.raw_value} #{gross_field.unit} × " \
          "#{DecimalHelper.format(gross_resolution.factor)}（#{gross_resolution.credential.id}）"
        end
      tare_conversion =
        if tare_resolution.identity
          "同单位直取 #{tare_field.raw_value}#{tare_field.unit}"
        else
          "#{tare_field.raw_value} #{tare_field.unit} × " \
          "#{DecimalHelper.format(tare_resolution.factor)}（#{tare_resolution.credential.id}）"
        end
      "净量 = 毛重[#{gross_conversion}] = #{DecimalHelper.format(gross_kg)}#{contract.unified_unit}" \
        " − 皮重[#{tare_conversion}] = #{DecimalHelper.format(tare_kg)}#{contract.unified_unit}" \
        " = #{DecimalHelper.format(net_kg)}#{contract.unified_unit}"
    end

    def fingerprint_for(determination)
      payload = {
        policy: POLICY_VERSION,
        contract_fingerprint: determination.contract_id,
        business_number: determination.business_number,
        status: determination.status,
        basis: determination.basis,
        net_value: determination.net_value,
        participants: determination.participants.map(&:fingerprint).sort,
        duplicates: determination.duplicates.map { |item| item['record_id'] }.sort,
        superseded: determination.superseded_chain.map { |item| item['record_id'] }.sort,
        hold_reasons: determination.hold_reasons.sort
      }
      Digest::SHA256.hexdigest(JSON.generate(payload))[0, 16]
    end

    def apply_reuse(determination, state)
      cached = state.cached_determination(determination.key)
      same_fingerprint = cached && cached['dependency_fingerprint'] == determination.fingerprint

      if cached && same_fingerprint && cached['status'] == 'published' && determination.published?
        determination.reused = true
        determination.computed_at = cached['computed_at'] || determination.computed_at
        determination.changes = []
        return
      end

      if cached && same_fingerprint && cached['status'] == determination.status &&
         cached.dig('net_weight', 'value') == determination.net_value
        state.store_determination(determination.key, determination.to_h)
        return
      end

      if cached
        previous_net = cached.dig('net_weight', 'value')
        change = {
          'business_number' => determination.business_number,
          'label' => label,
          'previous_status' => cached['status'],
          'previous_net_kg' => previous_net,
          'previous_credential_id' => cached['credential_id'],
          'previous_fingerprint' => cached['dependency_fingerprint'],
          'current_status' => determination.status,
          'current_net_kg' => determination.net_value,
          'current_fingerprint' => determination.fingerprint,
          'changed_at' => Time.now.utc.iso8601,
          'reason' => change_reason(cached, determination)
        }
        determination.changes = [change]
        state.append_history(
          change.merge('previous_determination' => cached, 'archived_at' => Time.now.utc.iso8601)
        )
      end

      state.store_determination(determination.key, determination.to_h)
    end

    def change_reason(cached, determination)
      return '待核项在新增/变更凭据后重新核算并发布' if cached['status'] == 'held' && determination.published?

      if determination.superseded_chain.any?
        '审批确认新版单据，新版原值替换旧版依赖，净重与血缘同步更新'
      elsif cached['dependency_fingerprint'] != determination.fingerprint
        '参与原值、版次或换算凭据发生变化'
      else
        '报告重算'
      end
    end
  end
end
