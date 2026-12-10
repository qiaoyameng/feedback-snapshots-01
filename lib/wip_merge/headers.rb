# frozen_string_literal: true

require "time"
require "digest"

module WipMerge
  # Header normalization, Chinese/English alias matching and value parsing.
  module Headers
    module_function

    # Strip BOM, whitespace and punctuation so "工单 编号" and "工单号" match.
    def normalize(header)
      s = header.to_s.strip
      s = s.sub(/\A﻿/, "")
      s = s.gsub(/[\s_\-\.\/\\()（）\[\]【】{}\]{}:：,，;；'"*#?？!！~`@&%^+=|>]+/, "")
      s.downcase
    end

    ALIASES = {
      work_order: %w[工单 工单号 工单编号 工单号码 生产工单 制造工单 workorder workorderno mo编号 monumber],
      source_order_no: %w[单号 原单号 原始单号 来源单号 单据号 单据编号 原单据号 订单号 来源订单号 sourceorderno originalorderno orderno],
      station: %w[工位 工位号 工位编号 工作站 工位名称 机台 机台号 station stationid workcenter workstation],
      shift: %w[班次 班别 班次名称 业务班次 生产班次 排班班次 shift shiftname],
      business_date: %w[业务日 业务日期 班次日期 生产日期 营业日 businessdate bizdate businessday],
      step: %w[工序 工序名称 步骤 步骤名称 操作 操作名称 作业 作业名称 工序步骤 step operation process stepname],
      process_code: %w[工序号 原工序号 工序编码 工序代码 工艺号 工艺编码 原工序编码 processcode opno operationcode processno],
      occurrence_id: %w[发生号 原发生号 发生编号 发生序号 记录号 流水号 操作记录号 事件号 occurrenceid occurrence no eventid recordid],
      ref_occurrence_id: %w[关联发生号 指向发生号 目标发生号 被关联发生号 对应发生号 refoccurrenceid targetoccurrenceid relatedoccurrenceid],
      old_occurrence_id: %w[旧发生号 旧原发生号 原发生号编号 oldoccurrenceid oldoccurrence oldeventid],
      receiving_occurrence_id: %w[接收发生号 接收号 接收记录号 新发生号 接收occurrence receivingoccurrenceid receivingoccurrence receiveoccurrence],
      kind: %w[操作类型 事件类型 记录类型 类型 操作 动作 状态 结果 操作结果 结果状态 事件状态 kind type action status result eventtype],
      confirmed_at: %w[来件确认时间 来件确认utc 来件确认时刻 来件确认 确认时间 确认时刻 接收确认时间 到件确认时间 到件时间 接收时间 收文时间 上报时间 提交时间 记录时间 confirmedat confirmedtime receipttime receivedat receivedtime confirmationtime],
      event_at: %w[发生时间 操作时间 业务发生时间 实际操作时间 eventat eventtime operatedat operationtime],
      signed: %w[签收状态 是否签收 签收标志 签收标记 已签收 签认状态 signed signedflag signstatus],
      signer: %w[签收人 签认人 签收方 签字人 signer signedby],
      approved_shift: %w[批准班次 订正班次 核准班次 approvedshift correctionshift],
      corrected_shift: %w[订正后班次 更正后班次 改后班次 correctedshift newshift],
      approval_status: %w[批准状态 审批状态 订正状态 核准状态 approvalstatus approvestatus correctionstatus],
      approved_occurrence_id: %w[订正发生号 批准发生号 订正目标发生号 correctionoccurrenceid approvedoccurrenceid],
      correction_id: %w[订正单号 订正编号 更正单号 订正号 correctionid correctionno correctiondoc],
      sign_doc_id: %w[签单号 签收单号 签单编号 签收单编号 签认单号 signdocid signoffid signno],
      declaration_id: %w[宣告单号 重关联单号 新表单号 关联宣告号 declarationid relinkid],
      site: %w[站点 工厂 厂区 来源站点 厂别 site factory plant sitecode],
      message_id: %w[来件号 消息号 凭据号 凭证号 messageid credentialid],
      note: %w[备注 说明 附注 注释 note remark memo comments],
      split_segments: %w[分段明细 分段交接明细 段明细 segments],
      allowed_shifts: %w[可归班次 允许班次 列归属班次 allowedshifts],
      approved_shifts: %w[订正批准班次 批准归属班次 approvedshifts],
      column_name: %w[宽表列名 列名 源列名 columnname column],
      file_name: %w[文件名 来源文件 sourcefile filename],
      group_key: %w[关联组 重关联组 关联编号 linkgroup groupid],
      link_decision: %w[当时关联决定 关联决定 重关联决定 关联认定 linkdecision decision],
      publication_id: %w[发布编号 发布单号 版本号 出版物编号 publicationid pubid version],
      published_at: %w[发布时间 发布时刻 发布时间utc publicationtime publishedat publishedtime],
      prior_status: %w[已发布状态 发布状态 当时状态 priorstatus publishedstatus],
    }.freeze

    CANONICAL_FIELD =
      ALIASES.each_with_object({}) do |(field, names), map|
        names.each { |name| map[normalize(name)] = field }
      end

    # Map a raw header to a canonical field, or nil.
    def field_for(header)
      CANONICAL_FIELD[normalize(header)]
    end

    # Build { canonical_field => raw_header } for a CSV header row.
    def column_map(headers)
      map = {}
      headers.each do |raw|
        f = field_for(raw)
        map[f] = raw if f && !map.key?(f)
      end
      map
    end

    SHIFT_DAY_PATTERNS = [/白班/, /日班/, /昼班/, /^白$/, /^日$/, /day/i, /(?:^|[^a-z])d(?:[^a-z]|$)/i].freeze
    SHIFT_NIGHT_PATTERNS = [/夜班/, /晚班/, /夜班?/, /^夜$/, /^晚$/, /night/i, /(?:^|[^a-z])n(?:[^a-z]|$)/i].freeze

    def canonical_shift(value)
      s = value.to_s.strip
      return nil if s.empty?
      return "白班" if SHIFT_DAY_PATTERNS.any? { |re| re.match?(s) } && !s.include?("夜") && !s.include?("晚")
      return "夜班" if SHIFT_NIGHT_PATTERNS.any? { |re| re.match?(s) }
      s
    end

    STEP_KEYWORDS = %w[复检 复验 复核 终检 终验 检验 质检 检测 验收 焊接 装配 下料 冲压 喷涂 涂装 包装 入库 巡检].freeze

    def canonical_step(value)
      s = value.to_s.to_s
      STEP_KEYWORDS.find { |kw| s.include?(kw) } || s.strip
    end

    # Remove shift/time/noise tokens so a wide column header yields its step name.
    def step_from_header(header)
      s = header.to_s
      s = s.gsub(/白班|夜班|日班|晚班|昼班/, "")
      s = s.gsub(/来件确认时间|来件确认时刻|确认时间|确认时刻|接收时间|到件时间|时间|时刻|日期|utc|UTC|at|time/i, "")
      s = s.gsub(/[_\-\.\/\\()（）\[\]【】:：,，;；'"*#\s]+/, "")
      s = s.sub(/\A(?:列|工序|步骤)+/, "").sub(/(?:列|工序|步骤)+\z/, "")
      canonical_step(s)
    end

    def shift_from_header(header)
      s = header.to_s
      return "白班" if s.include?("白") || s.include?("日班")
      return "夜班" if s.include?("夜") || s.include?("晚")
      nil
    end

    TIME_SUFFIX = /(来件确认时间|来件确认时刻|确认时间|确认时刻|接收时间|到件时间|时间|时刻|confirmed_?at|confirmed_?time|received_?at|receipt_?time|event_?at|time|at|utc)\z/i

    # Stem used to pair a value column with its timestamp column.
    def header_stem(header)
      normalize(header).gsub(TIME_SUFFIX, "")
    end

    # Parse a UTC timestamp. Naive timestamps are interpreted as UTC because the
    # contract states both sites report the UTC moment of incoming confirmation.
    def parse_utc(value)
      return nil if value.nil?
      s = value.to_s.strip
      return nil if s.empty?
      if (m = s.match(/\A(\d{4})-(\d{1,2})-(\d{1,2})[T ](\d{1,2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?\z/))
        y, mo, d, h, mi, se = m.captures[0..5].map(&:to_i)
        zone = m.captures[6]
        t = Time.utc(y, mo, d, h, mi, se || 0)
        if zone && zone != "Z"
          sign = zone.start_with?("-") ? -1 : 1
          zm = zone.match(/([+-])(\d{2}):?(\d{2})/)
          offset = sign * (zm[2].to_i * 3600 + zm[3].to_i * 60)
          t = t - offset
        end
        t
      else
        begin
          Time.parse(s).utc
        rescue StandardError
          nil
        end
      end
    end

    def utc_iso(time)
      time ? time.utc.strftime("%Y-%m-%dT%H:%M:%SZ") : ""
    end

    def business_date_of(value, confirmed_at)
      s = value.to_s.strip
      if (m = s.match(/(\d{4})[-\/.](\d{1,2})[-\/.](\d{1,2})/))
        format("%04d-%02d-%02d", m[1].to_i, m[2].to_i, m[3].to_i)
      elsif confirmed_at
        confirmed_at.utc.strftime("%Y-%m-%d")
      else
        ""
      end
    end

    # Normalize operation/result vocabulary to engine event kinds.
    def kind_from_text(text)
      s = text.to_s.strip
      return nil if s.empty?
      return :rework if s =~ /退回重做|退回返工|退回|返工|重做|返工重做|不合格| reopen|rework|returned/i
      return :sign if s =~ /重新签收|再次签收|补签|签收|签认|已签|signed|sign(?:ed)?/i
      return :correction if s =~ /订正|更正|修正|订正批准|correction|amend/i
      return :relink if s =~ /重关联|重新关联|合并为同一|同一次复检|宣告.*同一|同一.*复检|relink|merge/i
      # A completion wording wins over context tags such as "分段交接".
      return :complete if s =~ /复检完成|检验完成|完成复检|跨版合并接收完成|已完成|完成|合格|完工|complete|completed|finish|passed/i
      return :handoff if s =~ /分段交接|分段|交接|handoff|segment/i
      nil
    end

    def truthy?(value)
      v = value.to_s.strip.downcase
      %w[1 true yes y 是 已签收 签收 已签 √ ✓ 对].include?(v)
    end

    def site_from_text(text)
      s = text.to_s
      return "A" if s =~ /甲厂|工厂甲|甲站|站点甲|(?:^|[^a-z])a(?:[^a-z]|$)|factory[_\s-]?a|jia/i
      return "B" if s =~ /乙厂|工厂乙|乙站|站点乙|(?:^|[^a-z])b(?:[^a-z]|$)|factory[_\s-]?b|yi/i
      nil
    end

    ID_TOKEN = /\b[A-Za-z]{1,5}[-_][A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*\b/

    def extract_id(text)
      s = text.to_s
      if (m = s.match(/(?:发生号|旧发生号|接收发生号|记录号|流水号|编号|号)\s*[:：]?\s*([A-Za-z0-9][A-Za-z0-9\-_]{2,})/))
        m[1]
      else
        (m = s.match(ID_TOKEN)) ? m[0] : nil
      end
    end

    def sha256_file(path)
      digest = Digest::SHA256.new
      File.open(path, "rb") { |io| digest.update(io.read(1 << 16)) while !io.eof? }
      digest.hexdigest
    end
  end
end
