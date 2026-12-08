# frozen_string_literal: true

module Commission
  # 旧柜台表单（.cf，CFORM/1）的解析与回写。
  #
  # 行语法（UTF-8 文本，终端可直接重跑/肉眼核对）：
  #   CFORM/1
  #   FORM_ID=<表单号>
  #   TITLE=<标题>
  #   ISSUED_AT=<签发日期>
  #   GROUP|<gid>|<组标题>|<签发序号>
  #   SLOT|<gid>|<cell>|<显示号 no>|<工序 code>|<名称>|<标记段...>
  #
  # SLOT 行前 6 个竖线字段是身份信息；其余为 "TAG=value" 标记段：
  #   T=<扭矩>   数字按 Float 还原；无法解析的原文保留为字符串（交给 Dry 报类型错）
  #   S=<状态>   如 withdrawn / exempt（前置筛选用）
  #   X=<补件来源 uid>
  #   C=<更正单号>
  #   V=<结论>   关键：`V=` 空段表示“已登记空格”；整行没有 V 段表示“原本没填的槽”。
  class CounterFormParser
    MAGIC = CF_FORMAT

    def self.parse(source)
      new(source).parse
    end

    def self.parse_file(path)
      parse(File.read(path, encoding: "UTF-8"))
    end

    def initialize(source)
      @source = source
      @line_no = 0
    end

    def parse
      form_id = nil
      title = nil
      issued_at = nil
      groups = []
      current_group = nil
      seen_magic = false

      @source.each_line do |raw_line|
        @line_no += 1
        line = raw_line.chomp
        next if line.empty? || line.start_with?("#")

        if line == MAGIC
          seen_magic = true
          next
        end
        raise FormatParseError, "#{@line_no}: 缺少 #{MAGIC} 魔数" unless seen_magic || line.start_with?("FORM_ID=")

        case line
        when /\AFORM_ID=(.*)\z/
          form_id = Regexp.last_match(1)
        when /\ATITLE=(.*)\z/
          title = Regexp.last_match(1)
        when /\AISSUED_AT=(.*)\z/
          issued_at = Regexp.last_match(1)
        when /\AGROUP\|/
          current_group = parse_group_line(line)
          groups << current_group
        when /\ASLOT\|/
          raise FormatParseError, "#{@line_no}: SLOT 出现在任何 GROUP 之前" if current_group.nil?

          current_group.add(parse_slot_line(line, current_group))
        else
          raise FormatParseError, "#{@line_no}: 无法识别的柜台表单行: #{line.inspect}"
        end
      end

      raise FormatParseError, "柜台表单缺少 #{MAGIC} 魔数" unless seen_magic
      raise FormatParseError, "柜台表单缺少 FORM_ID" if form_id.nil? || form_id.empty?
      raise FormatParseError, "柜台表单没有任何 GROUP" if groups.empty?

      Grid.new(
        kind: FORMAT_COUNTER,
        form_id: form_id,
        title: title.to_s,
        issued_at: issued_at.to_s,
        groups: groups
      )
    end

    private

    def parse_group_line(line)
      parts = line.split("|")
      raise FormatParseError, "#{@line_no}: GROUP 行字段不足: #{line.inspect}" if parts.size < 4

      _tag, gid, group_title, order = parts
      Group.new(gid: gid, title: group_title, order: order)
    end

    def parse_slot_line(line, group)
      parts = line.split("|")
      if parts.size < 6
        raise FormatParseError, "#{@line_no}: SLOT 行身份字段不足: #{line.inspect}"
      end

      _tag, gid, cell, display_no, code, name = parts[0, 6]
      if gid != group.gid
        raise FormatParseError,
              "#{@line_no}: SLOT 的 gid=#{gid.inspect} 与当前 GROUP=#{group.gid.inspect} 不一致"
      end

      attrs = {
        gid: gid, cell: cell, display_no: display_no, code: code, name: name
      }

      parts[6..].each do |segment|
        key, value = segment.split("=", 2)
        raise FormatParseError, "#{@line_no}: 非法标记段 #{segment.inspect}" if key.nil?

        case key
        when "T" then attrs[:torque] = parse_torque(value)
        when "S" then attrs[:status] = value
        when "X" then attrs[:supplement_of] = value
        when "C" then attrs[:correction_id] = value
        when "V"
          # 出现 V 段（即使值为空）即“已登记”；不出现才是 missing。
          attrs[:verdict_present] = true
          attrs[:verdict] = value
        else
          raise FormatParseError, "#{@line_no}: 未知 SLOT 标记 #{key.inspect}"
        end
      end

      Slot.new(**attrs)
    end

    def parse_torque(value)
      return nil if value.nil? || value.empty?

      Float(value)
    rescue ArgumentError, TypeError
      value # 保留无法 coerce 的原文，交给 Dry::Schema 报类型错误
    end
  end

  # 旧柜台表单的规范回写器。输出可被 CounterFormParser 原样重开。
  class CounterFormWriter
    HEADER = <<~HEADER.chomp
      # GSB1109-PERSONAL-62921 干线试车 · 旧柜台表单（CFORM/1）
      # 稳定格位身份 = "<gid>/<cell>"；显示号 no 仅用于界面。
      # SLOT 行中 V= 空段表示“已登记空格”；整行无 V 段表示“原本没填的槽”。
    HEADER

    def self.serialize(grid)
      new(grid).serialize
    end

    def self.write_file(path, grid)
      FileUtils.mkdir_p(File.dirname(path))
      File.write(path, serialize(grid), encoding: "UTF-8")
      path
    end

    def initialize(grid)
      @grid = grid
    end

    def serialize
      lines = [HEADER, CF_FORMAT,
               "FORM_ID=#{@grid.form_id}",
               "TITLE=#{@grid.title}",
               "ISSUED_AT=#{@grid.issued_at}"]

      @grid.groups.sort_by(&:order).each do |group|
        lines << "GROUP|#{group.gid}|#{group.title}|#{group.order}"
        group.slots.each { |slot| lines << render_slot_line(slot) }
      end

      +(lines.join("\n") + "\n")
    end

    # 单笔增量也复用同一行渲染，保证增量与全量回写对空/缺的编码完全一致。
    def render_slot_line(slot)
      fields = ["SLOT", slot.gid, slot.cell, slot.display_no, slot.code, slot.name]

      fields << "T=#{format_torque(slot.torque)}" unless slot.torque.nil?
      fields << "S=#{slot.status}" if slot.status
      fields << "X=#{slot.supplement_of}" if slot.supplement_of
      fields << "C=#{slot.correction_id}" if slot.correction_id

      if slot.verdict_present
        fields << "V=#{slot.verdict.to_s}" # 空字符串 => 显式登记空格
      end
      # verdict_present == false（missing）时故意不写 V 段。

      fields.join("|")
    end

    private

    def format_torque(value)
      return value.to_s unless value.is_a?(Numeric)

      value.to_f == value.to_f.round(1) ? format("%.1f", value.to_f) : value.to_s
    end
  end
end
