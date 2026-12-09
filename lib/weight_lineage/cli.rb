# frozen_string_literal: true

require 'json'
require_relative 'engine'
require_relative 'demo'

module WeightLineage
  class CLI
    def self.start(argv)
      new(argv).run
    end

    def initialize(argv, stdout: $stdout, stderr: $stderr)
      @argv = argv.dup
      @stdout = stdout
      @stderr = stderr
    end

    def run
      command = @argv.shift || 'demo'
      case command
      when 'demo'
        run_demo
      when 'run'
        run_job
      when 'verify'
        run_verify
      when 'help', '-h', '--help'
        usage
        0
      else
        @stderr.puts "未知命令: #{command}"
        usage
        2
      end
    rescue WeightLineage::Error => e
      @stderr.puts "作业失败: #{e.message}"
      exit 1
    end

    private

    def run_demo
      package_dir = @argv.shift || Demo.default_package_dir
      index = Demo.run(package_dir: package_dir, io: @stdout)
      index[:overall_passed] ? 0 : 1
    end

    def run_job
      task_dir = @argv.shift
      unless task_dir && File.directory?(task_dir)
        @stderr.puts '用法: weight-lineage run TASK_DIR [--out DIR] [--label LABEL] [--contract contract.json]'
        return 2
      end

      options = parse_options
      output_dir = options[:out] || File.join(task_dir, 'out')
      result = Engine.new(
        task_dir: task_dir,
        out_dir: output_dir,
        label: options[:label] || 'run',
        contract_name: options[:contract] || 'contract.json'
      ).run

      @stdout.puts "作业完成: #{result.label}"
      result.determinations.sort_by(&:business_number).each do |determination|
        @stdout.puts format(
          '  %-16s %-4s %-8s net=%s credential=%s',
          determination.business_number,
          determination.status_label,
          determination.basis_label || '无依据',
          determination.net_value || '-',
          determination.credential_id
        )
        determination.hold_reasons.each { |reason| @stdout.puts "      待核: #{reason}" }
      end
      @stdout.puts "凭据目录: #{File.join(output_dir, 'runs', result.label)}"
      0
    end

    def run_verify
      evidence_dir = @argv.shift
      credential_path =
        if evidence_dir && File.file?(evidence_dir)
          evidence_dir
        elsif evidence_dir && File.file?(File.join(evidence_dir, 'current', 'lineage_credential.json'))
          File.join(evidence_dir, 'current', 'lineage_credential.json')
        else
          @stderr.puts '用法: weight-lineage verify EVIDENCE_OUT_DIR 或 lineage_credential.json'
          return 2
        end

      credential = JSON.parse(File.read(credential_path))
      failures = []
      credential['determinations'].each do |determination|
        next unless determination['status'] == 'published'

        participants = determination['participants']
        if participants.empty?
          failures << "#{determination['business_number']}: 已发布但无参与字段"
          next
        end

        participants.each do |participant|
          %w[source_path actual_header csv_row document_version conversion].each do |key|
            value = participant[key]
            empty = value.nil? || (value.is_a?(Hash) && value.empty?) || value.to_s.empty?
            failures << "#{determination['business_number']}: 参与字段缺少 #{key}" if empty
          end
        end

        if determination['basis'] == 'gross_minus_tare'
          by_role = participants.group_by { |participant| participant['role'] }
          gross = by_role['gross']&.first&.dig('normalized_value_kg')
          tare = by_role['tare']&.first&.dig('normalized_value_kg')
          if gross && tare
            computed = DecimalHelper.format(BigDecimal(gross) - BigDecimal(tare))
            if computed != determination.dig('net_weight', 'value')
              failures << "#{determination['business_number']}: 反算净量 #{computed} != 凭据 #{determination.dig('net_weight', 'value')}"
            end
          end
        elsif determination['basis'] == 'signed_original_net'
          net = participants.find { |participant| participant['role'] == 'net' }
          normalized = net&.dig('normalized_value_kg')
          if normalized && normalized != determination.dig('net_weight', 'value')
            failures << "#{determination['business_number']}: 原净重换算 #{normalized} != 发布 #{determination.dig('net_weight', 'value')}"
          end
        end
      end

      if failures.empty?
        @stdout.puts "凭据反查校验通过: #{credential_path}（#{credential['determinations'].size} 个业务号）"
        0
      else
        @stderr.puts "凭据反查校验失败:"
        failures.each { |failure| @stderr.puts "  - #{failure}" }
        1
      end
    end

    def parse_options
      options = {}
      until @argv.empty?
        token = @argv.shift
        case token
        when '--out' then options[:out] = @argv.shift
        when '--label' then options[:label] = @argv.shift
        when '--contract' then options[:contract] = @argv.shift
        else
          @stderr.puts "未知选项: #{token}"
        end
      end
      options
    end

    def usage
      @stdout.puts <<~USAGE
        WeightLineage #{WeightLineage::VERSION} — 净重反查原字段血缘作业（SmarterCSV 真实收发）

        用法:
          weight-lineage demo [PACKAGE_DIR]
              运行样件四阶段时间线与两个换列/新版单位出件，生成 evidence/ 凭据总册

          weight-lineage run TASK_DIR [--out DIR] [--label LABEL] [--contract FILE]
              对含 contract.json 与来件的作业目录执行一次血缘核净并出件

          weight-lineage verify EVIDENCE_DIR|lineage_credential.json
              从成品凭据反向校验参与原值、版次与净量算式
      USAGE
    end
  end
end
