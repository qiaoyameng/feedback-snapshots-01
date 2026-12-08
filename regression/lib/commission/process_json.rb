# frozen_string_literal: true

require "json"

module Commission
  # JSON 工序表（PROCESS_SHEET/1）的解析与回写。
  #
  # 两层变长数组：groups[] 为外层组数组，每组 processes[] 为内层工序槽数组。
  # 空/缺编码与旧柜台表单严格对齐：
  #   "verdict": "ok"  -> filled
  #   "verdict": ""    -> registered_blank（已登记空格，键存在）
  #   没有 verdict 键  -> missing（原本没填的槽）
  class ProcessJsonParser
    def self.parse(source)
      new(source).parse
    end

    def self.parse_file(path)
      parse(File.read(path, encoding: "UTF-8"))
    end

    def initialize(source)
      @source = source
    end

    def parse
      data = JSON.parse(@source)
      unless data.is_a?(Hash) && data["format"] == JSON_FORMAT
        raise FormatParseError, "JSON 工序表缺少 #{JSON_FORMAT} 格式标记"
      end
      raise FormatParseError, "JSON 工序表缺少 sheet_id" if data["sheet_id"].to_s.empty?
      raise FormatParseError, "JSON 工序表 groups 必须是数组" unless data["groups"].is_a?(Array)

      groups = data["groups"].each_with_index.map do |group_h, gi|
        raise FormatParseError, "groups[#{gi}] 必须是对象" unless group_h.is_a?(Hash)
        raise FormatParseError, "groups[#{gi}] 缺少 group_id" if group_h["group_id"].to_s.empty?
        raise FormatParseError, "groups[#{gi}].processes 必须是数组" unless group_h["processes"].is_a?(Array)

        group = Group.new(
          gid: group_h["group_id"],
          title: group_h["group_title"].to_s,
          order: group_h["order"] || gi + 1
        )

        group_h["processes"].each_with_index do |slot_h, si|
          raise FormatParseError, "groups[#{gi}].processes[#{si}] 必须是对象" unless slot_h.is_a?(Hash)

          group.add(parse_slot(slot_h, group.gid, "groups[#{gi}].processes[#{si}]"))
        end
        group
      end

      Grid.new(
        kind: FORMAT_JSON,
        form_id: data["sheet_id"],
        title: data["title"].to_s,
        issued_at: data["issued_at"].to_s,
        groups: groups
      )
    rescue JSON::ParserError => e
      raise FormatParseError, "JSON 解析失败: #{e.message}"
    end

    private

    def parse_slot(h, gid, at)
      %w[cell display_no code name].each do |key|
        raise FormatParseError, "#{at} 缺少 #{key}" if h[key].nil? || h[key].to_s.empty?
      end

      attrs = {
        gid: gid,
        cell: h["cell"],
        display_no: h["display_no"],
        code: h["code"],
        name: h["name"],
        torque: parse_torque(h["torque"]),
        status: h["status"],
        supplement_of: h["supplement_of"],
        correction_id: h["correction_id"]
      }

      if h.key?("verdict")
        attrs[:verdict_present] = true
        attrs[:verdict] = h["verdict"].nil? ? "" : h["verdict"].to_s
      end

      Slot.new(**attrs)
    end

    def parse_torque(value)
      return nil if value.nil?
      return value if value.is_a?(Numeric)
      return nil if value.is_a?(String) && value.empty?

      Float(value)
    rescue ArgumentError, TypeError
      value # 保留非法原文（如 "BAD"），交给 Dry 报类型错
    end
  end

  class ProcessJsonWriter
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
      JSON.pretty_generate(to_h) + "\n"
    end

    # 单个槽位的 JSON 片段（增量补丁与全量回写共用同一编码规则）。
    def slot_h(slot)
      h = {
        "cell" => slot.cell,
        "display_no" => slot.display_no,
        "code" => slot.code,
        "name" => slot.name
      }
      h["torque"] = slot.torque if !slot.torque.nil?
      h["status"] = slot.status if slot.status
      h["supplement_of"] = slot.supplement_of if slot.supplement_of
      h["correction_id"] = slot.correction_id if slot.correction_id

      if slot.verdict_present
        h["verdict"] = slot.verdict.to_s # "" => 显式已登记空格
      end
      # missing 时不写 verdict 键。

      h
    end

    def group_h(group)
      {
        "group_id" => group.gid,
        "group_title" => group.title,
        "order" => group.order,
        "processes" => group.slots.map { |slot| slot_h(slot) }
      }
    end

    def to_h
      {
        "format" => JSON_FORMAT,
        "sheet_id" => @grid.form_id,
        "title" => @grid.title,
        "issued_at" => @grid.issued_at,
        "groups" => @grid.groups.sort_by(&:order).map { |group| group_h(group) }
      }
    end
  end
end
