# frozen_string_literal: true

require "csv"

module MeterReconciliation
  module CsvIo
    HEADER_ALIASES = {
      "event_no" => %w[event_no eventid eventnumber eventno real_event_no
                        事件号 真实事件号 终端事件号 事件编号 事件序号],
      "device_id" => %w[device_id deviceid device 设备编号 设备号 机台编号 机台号 机台 设备],
      "cycle_id" => %w[cycle_id cycleid cycle counting_cycle countingcycle period_id
                        计数周期 计数周期号 周期号 周期编号 设备周期 签核周期],
      "shift" => %w[shift shift_name shiftname shift_id shiftid 班次 采集班次 班别 班次名称],
      "shift_date" => %w[shift_date shiftdate shift_day 班次日期 班次归属日 日期 班次日],
      "occurred_at" => %w[occurred_at occurredat collected_at collectedat timestamp time
                           reading_at readingat event_time eventtime 采集时间 上报时间
                           读数时间 发生时间 时间],
      "reading" => %w[reading cumulative_reading cumulativereading total_reading totalreading
                      meter_reading meterreading counter_reading counterreading value
                      原读数 原始读数 累计读数 累计产量读数 表读数 计数器读数 读数 累计值],
      "sequence" => %w[sequence seq order_no orderno 序号 顺序号 行序号],
      "work_order_id" => %w[work_order_id workorderid work_order workorder wo_id wo
                            工单编号 工单号 工单 工单号码],
      "opening_total" => %w[opening_total openingtotal opening_reading openingreading
                            start_total starttotal starting_total startingtotal initial_total
                            起始总量 期初总量 周期起始总量 首笔起始总量 起始读数 期初读数],
      "issued_at" => %w[issued_at issuedat issued_time issuedtime issue_time 下达时间 签发时间 工单时间],
      "cycle_signature" => %w[cycle_signature cyclesignature signature signed_by signedby
                              周期签名 设备签核 签核 签名],
      "restart_id" => %w[restart_id restartid restart_no restartno 重启编号 重启记录号 重开编号 重启单号],
      "baseline_reading" => %w[baseline_reading baselinereading reset_reading resetreading
                                post_restart_reading postrestartreading restart_reading
                                restartreading 重启后读数 重开后读数 重开结果读数 重启基线 归零读数 起始读数],
      "restarted_at" => %w[restarted_at restartedat restart_time restarttime restart_at restartat
                           重启时间 重开时间 重启时刻],
      "result_ref" => %w[result_ref resultref result_doc resultdoc restart_result_id
                         重开结果单号 重开结果编号 重启结果单号 结果单号],
      "correction_id" => %w[correction_id correctionid erratum_id erratumid revision_id
                             revisionid 勘误编号 勘误单号 修订编号 更正单号 更正编号],
      "target_event_no" => %w[target_event_no targeteventno target_event targetevent event_no
                             目标事件号 对应事件号 被更正事件号 原事件号],
      "old_reading" => %w[old_reading oldreading actual_old_reading actualoldreading
                          named_old_reading 原读数 实际旧读数 点名旧读数 旧读数 被更正读数],
      "corrected_reading" => %w[corrected_reading correctedreading new_reading newreading
                                 approved_reading approvedreading revised_reading
                                 更正后读数 修订后读数 修订读数 获准读数 新读数 更正读数],
      "approved_at" => %w[approved_at approvedat approved_time approvedtime approved_on
                          批准时间 获准时间 核准时间 审批时间],
      "approved" => %w[approved is_approved isapproved approval_status approvalstatus
                       approval 审批状态 批准状态 核准状态 是否批准 获准状态],
      "reason" => %w[reason note remark 原因 说明 备注 更正原因],
      "device_name" => %w[device_name devicename name 设备名称 机台名称 机台名],
      "confirmed" => %w[confirmed is_confirmed isconfirmed confirmation status
                        已确认 确认状态 确认 签认状态 状态],
      "signed" => %w[signed is_signed issigned sign_status 已签 已签署 签核状态 签署状态]
    }.freeze

    TRUTHY = %w[true 1 y yes t 是 已确认 已签 已签署 确认 已批准 获准 已获准 approved confirmed signed].freeze
    FALSY = %w[false 0 n no f 否 未确认 待确认 未签 未批准 rejected pending].freeze

    module_function

    def normalize_header(header)
      header.to_s.strip.delete_prefix("﻿").downcase.gsub(/[\s_\-\/]/, "")
    end

    def canonical_headers(headers)
      normalized = headers.map { |header| normalize_header(header) }
      map = {}
      HEADER_ALIASES.each do |canonical, aliases|
        alias_forms = [canonical.to_s] + aliases
        found = alias_forms.map { |alias_name| normalize_header(alias_name) }.find { |form| normalized.include?(form) }
        map[canonical] = headers[normalized.index(found)] if found
      end
      map
    end

    def truthy?(value)
      return true if value == true
      return false if value == false || value.nil?

      TRUTHY.include?(value.to_s.strip.downcase) || value.to_s.strip == "是"
    end

    def falsy?(value)
      return true if value == false
      return false if value == true || value.nil?

      FALSY.include?(value.to_s.strip.downcase)
    end

    def boolean?(value)
      truthy?(value) || falsy?(value)
    end

    def boolean_value(value, default: true)
      return default if value.nil? || value.to_s.strip.empty?

      truthy?(value)
    end

    def each_record(path)
      File.open(path, "r:bom|utf-8") do |io|
        csv = CSV.new(io, headers: true)
        csv.each do |row|
          headers = row.headers.compact
          mapping = canonical_headers(headers)
          record = {}
          mapping.each do |canonical, original_header|
            record[canonical] = row[original_header]
          end
          yield record, csv.lineno
        end
      end
    end

    def read_records(path)
      records = []
      each_record(path) { |record, row_number| records << [record, row_number] }
      records
    end

    def write_csv(path, headers, rows)
      directory = File.dirname(path)
      FileUtils.mkdir_p(directory) unless directory == "." || directory.empty?
      CSV.open(path, "w", write_headers: true, encoding: "utf-8") do |csv|
        csv << headers
        rows.each { |row| csv << headers.map { |header| row[header] } }
      end
      path
    end

    def write_csv_str(headers, rows)
      CSV.generate do |csv|
        csv << headers
        rows.each { |row| csv << headers.map { |header| row[header] } }
      end
    end
  end
end

require "fileutils"
