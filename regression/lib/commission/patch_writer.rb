# frozen_string_literal: true

require "json"

module Commission
  # 单笔更正的增量写出物。bytesize 即“写出量”，与完整回写文档字节数对比，
  # 回归要求单笔增量低于完整回写的一成（万工序夹具上断言）。
  class Delta
    attr_reader :format, :correction_id, :target_uid, :artifact, :operations, :empty

    def initialize(format:, correction_id:, target_uid:, artifact:, operations:, empty: false)
      @format = format
      @correction_id = correction_id
      @target_uid = target_uid
      @artifact = artifact
      @operations = operations
      @empty = empty
    end

    def bytesize
      @artifact.bytesize
    end

    def empty?
      @empty || @operations.empty?
    end
  end

  # 生成两种原格式各自的最小增量，并提供把增量应用回原始格式文本的 applier。
  class PatchWriter
    DELTA_MAGIC = "COMMISSION-DELTA/1"

    def self.for_correction(grid, correction, format)
      slot = grid.find_slot(correction.target_uid)

      case format
      when FORMAT_COUNTER then counter_delta(correction, slot)
      when FORMAT_JSON then json_delta(correction, slot)
      else raise ArgumentError, format.inspect
      end
    end

    def self.empty_delta(format, correction_id)
      artifact =
        case format
        when FORMAT_COUNTER
          "#{DELTA_MAGIC}\nCORRECTION|#{correction_id}|NO_OP|true\n"
        when FORMAT_JSON
          JSON.pretty_generate(
            "delta_format" => DELTA_MAGIC,
            "correction_id" => correction_id,
            "operations" => []
          ) + "\n"
        else raise ArgumentError, format.inspect
        end

      Delta.new(
        format: format, correction_id: correction_id, target_uid: nil,
        artifact: artifact, operations: [], empty: true
      )
    end

    def self.counter_delta(correction, slot)
      line = CounterFormWriter.new(nil).render_slot_line(slot)
      artifact = <<~TEXT
        # #{DELTA_MAGIC} 单笔跨组更正增量（按稳定坐标定位，只重写目标 SLOT 行）
        #{DELTA_MAGIC}
        CORRECTION|#{correction.id}|TARGET|#{slot.uid}|ORIGIN|#{correction.origin_uid}
        REPLACE_SLOT
        #{line}
      TEXT

      operations = [{ "op" => "replace_slot_line", "uid" => slot.uid }]
      Delta.new(
        format: FORMAT_COUNTER, correction_id: correction.id, target_uid: slot.uid,
        artifact: artifact, operations: operations
      )
    end

    def self.json_delta(correction, slot)
      operations = correction.attributes.map do |field, value|
        { "op" => "set", "uid" => slot.uid, "field" => field.to_s, "value" => value }
      end

      doc = {
        "delta_format" => DELTA_MAGIC,
        "correction_id" => correction.id,
        "target_uid" => slot.uid,
        "origin_uid" => correction.origin_uid,
        "operations" => operations
      }
      artifact = JSON.pretty_generate(doc) + "\n"
      Delta.new(
        format: FORMAT_JSON, correction_id: correction.id, target_uid: slot.uid,
        artifact: artifact, operations: operations
      )
    end
  end

  # 把 Delta 应用回【原始格式源文本】，产出回写后的原格式文本。
  # 定位一律走稳定坐标，不使用显示号或数组下标。
  class PatchApplier
    def self.apply(source, delta)
      case delta.format
      when FORMAT_COUNTER then apply_counter(source, delta)
      when FORMAT_JSON then apply_json(source, delta)
      else raise ArgumentError, delta.format.inspect
      end
    end

    def self.apply_counter(source, delta)
      return source if delta.empty?

      replacement_line = delta.artifact.lines.map(&:strip).find { |line| line.start_with?("SLOT|") }
      raise FormatParseError, "CF 增量中找不到 REPLACE 的 SLOT 行" if replacement_line.nil?

      parts = replacement_line.split("|")
      target_gid = parts[1]
      target_cell = parts[2]

      replaced = false
      output = source.each_line.map do |raw|
        line = raw.chomp
        if line.start_with?("SLOT|")
          existing = line.split("|")
          if existing[1] == target_gid && existing[2] == target_cell
            replaced = true
            replacement_line
          else
            line
          end
        else
          line
        end
      end

      raise CommissionError, "CF 原表中找不到坐标 #{target_gid}/#{target_cell} 的 SLOT 行" unless replaced

      out = output.join("\n")
      out << "\n" unless out.end_with?("\n")
      out
    end

    def self.apply_json(source, delta)
      return source if delta.empty?

      data = JSON.parse(source)
      target_uid = delta.target_uid
      gid, cell = target_uid.split("/", 2)

      group = data["groups"].find { |g| g["group_id"] == gid }
      raise CommissionError, "JSON 原表中找不到组 #{gid}" if group.nil?

      slot_h = group["processes"].find { |p| p["cell"] == cell }
      raise CommissionError, "JSON 原表组 #{gid} 中找不到格位 #{cell}" if slot_h.nil?

      delta.operations.each do |op|
        next unless op["op"] == "set"

        slot_h[op["field"]] = op["value"]
      end

      JSON.pretty_generate(data) + "\n"
    end
  end
end
