# frozen_string_literal: true

module Commission
  Checkpoint = Struct.new(:revision, :view, :outcome, keyword_init: true)

  CorrectionPhase = Struct.new(
    :format, :correction, :first_change, :second_change,
    :delta_first, :delta_second,
    :patched_once_source, :patched_twice_same_delta_source, :patched_second_edit_source,
    :full_document, :full_reopened_grid,
    :patched_once_grid, :patched_twice_grid, :patched_second_edit_grid,
    :delta_bytes, :full_bytes,
    keyword_init: true
  ) do
    def delta_ratio
      return 0.0 if full_bytes.to_i.zero?

      delta_bytes.to_f / full_bytes
    end
  end

  ScenarioResult = Struct.new(
    :case_id, :expected, :output_dir,
    :cf_source, :json_source, :cf_grid, :json_grid,
    :cf_checkpoints, :json_checkpoints,
    :correction, :cf_phase, :json_phase,
    keyword_init: true
  ) do
    def checkpoints_for(format)
      format == FORMAT_COUNTER ? cf_checkpoints : json_checkpoints
    end

    def phase_for(format)
      format == FORMAT_COUNTER ? cf_phase : json_phase
    end
  end

  # 把“解析两种原格式 -> 前置筛选 -> 三轮显示（签发序/两轮不同重排）->
  # 真实 Dry::Schema 回执 -> 一次跨组更正连续两次 -> 增量写出量计量 ->
  # 两种原格式全量回写与增量补丁回写 -> 重开”整条链路一次跑通。
  class Scenario
    def initialize(case_dir:, output_dir:, expected_file: nil)
      @case_dir = case_dir
      @output_dir = output_dir
      @expected_file = expected_file || File.join(case_dir, "expected_62921.json")
      FileUtils.mkdir_p(output_dir)
    end

    def run!
      expected = JSON.parse(File.read(@expected_file, encoding: "UTF-8"))
      correction = Correction.from_manifest(expected.fetch("correction"))

      cf_path = File.join(@case_dir, "counter_form_62921.cf")
      json_path = File.join(@case_dir, "process_sheet_62921.json")

      cf_source = File.read(cf_path, encoding: "UTF-8")
      json_source = File.read(json_path, encoding: "UTF-8")

      cf_grid = CounterFormParser.parse(cf_source)
      json_grid = ProcessJsonParser.parse(json_source)

      filter = PreFilter.new

      cf_checkpoints = build_checkpoints(cf_grid, filter)
      json_checkpoints = build_checkpoints(json_grid, filter)

      cf_phase = run_correction_phase(
        grid: cf_grid, source: cf_source, format: FORMAT_COUNTER,
        correction: correction, artifact_name: "counter_form_62921"
      )
      json_phase = run_correction_phase(
        grid: json_grid, source: json_source, format: FORMAT_JSON,
        correction: correction, artifact_name: "process_sheet_62921"
      )

      # 更正后再按签发序校验一次，得到 after_correction 回执。
      after_revision = OrderRevision.new(
        id: "after-correction", strategy: :issued,
        description: "跨组更正连续应用两次后的签发序复检"
      )
      cf_after = Checkpoint.new(
        revision: after_revision,
        view: DisplayView.new(cf_grid, revision: after_revision, filter: filter),
        outcome: nil
      )
      cf_after.outcome = cf_after.view.validate(FORMAT_COUNTER)

      json_after = Checkpoint.new(
        revision: after_revision,
        view: DisplayView.new(json_grid, revision: after_revision, filter: filter),
        outcome: nil
      )
      json_after.outcome = json_after.view.validate(FORMAT_JSON)

      ScenarioResult.new(
        case_id: expected["case_id"],
        expected: expected,
        output_dir: @output_dir,
        cf_source: cf_source,
        json_source: json_source,
        cf_grid: cf_grid,
        json_grid: json_grid,
        cf_checkpoints: cf_checkpoints + [cf_after],
        json_checkpoints: json_checkpoints + [json_after],
        correction: correction,
        cf_phase: cf_phase,
        json_phase: json_phase
      )
    end

    private

    def build_checkpoints(grid, filter)
      [
        OrderRevision.initial,
        OrderRevision.round_one_reverse,
        OrderRevision.round_two_lex
      ].map do |revision|
        view = DisplayView.new(grid, revision: revision, filter: filter)
        Checkpoint.new(revision: revision, view: view, outcome: view.validate(grid.kind))
      end
    end

    def run_correction_phase(grid:, source:, format:, correction:, artifact_name:)
      first_change = CorrectionApplier.apply(grid, correction)
      delta_first = PatchWriter.for_correction(grid, correction, format)

      second_change = CorrectionApplier.apply(grid, correction)
      delta_second =
        if second_change.changed?
          PatchWriter.for_correction(grid, correction, format)
        else
          PatchWriter.empty_delta(format, correction.id)
        end

      # 增量补丁应用回原始格式源：第一次更正。
      patched_once = PatchApplier.apply(source, delta_first)
      # 同一笔跨组补件连续改第二次（重复投递同一增量）：坐标替换必须幂等。
      patched_twice_same_delta = PatchApplier.apply(patched_once, delta_first)
      # 第二次“更正动作”（幂等 no-op 增量）再应用一次。
      patched_second_edit = PatchApplier.apply(patched_once, delta_second)

      full_document =
        if format == FORMAT_COUNTER
          CounterFormWriter.serialize(grid)
        else
          ProcessJsonWriter.serialize(grid)
        end

      # 落盘后重新打开，验证“回写 -> 原格式重开”。
      full_path = File.join(@output_dir, "#{artifact_name}.rewritten.#{ext(format)}")
      File.write(full_path, full_document, encoding: "UTF-8")
      full_reopened = parse_document(full_document, format)

      patched_once_path = File.join(@output_dir, "#{artifact_name}.patched-once.#{ext(format)}")
      File.write(patched_once_path, patched_once, encoding: "UTF-8")
      patched_once_grid = parse_document(patched_once, format)

      patched_twice_path = File.join(@output_dir, "#{artifact_name}.patched-twice.#{ext(format)}")
      File.write(patched_twice_path, patched_twice_same_delta, encoding: "UTF-8")
      patched_twice_grid = parse_document(patched_twice_same_delta, format)

      patched_second_path = File.join(@output_dir, "#{artifact_name}.patched-second-edit.#{ext(format)}")
      File.write(patched_second_path, patched_second_edit, encoding: "UTF-8")
      patched_second_grid = parse_document(patched_second_edit, format)

      delta_path = File.join(@output_dir, "#{artifact_name}.delta.#{format == FORMAT_COUNTER ? 'patch' : 'delta.json'}")
      File.write(delta_path, delta_first.artifact, encoding: "UTF-8")

      CorrectionPhase.new(
        format: format,
        correction: correction,
        first_change: first_change,
        second_change: second_change,
        delta_first: delta_first,
        delta_second: delta_second,
        patched_once_source: patched_once,
        patched_twice_same_delta_source: patched_twice_same_delta,
        patched_second_edit_source: patched_second_edit,
        full_document: full_document,
        full_reopened_grid: full_reopened,
        patched_once_grid: patched_once_grid,
        patched_twice_grid: patched_twice_grid,
        patched_second_edit_grid: patched_second_grid,
        delta_bytes: delta_first.bytesize,
        full_bytes: full_document.bytesize
      )
    end

    def ext(format)
      format == FORMAT_COUNTER ? "cf" : "json"
    end

    def parse_document(source, format)
      case format
      when FORMAT_COUNTER then CounterFormParser.parse(source)
      when FORMAT_JSON then ProcessJsonParser.parse(source)
      else raise ArgumentError, format.inspect
      end
    end
  end
end
