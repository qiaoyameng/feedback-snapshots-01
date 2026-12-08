# frozen_string_literal: true

# RSpec 引导文件：把仓库自带的 dry-schema（lib/）与本回归包的领域库
# （regression/lib）加入加载路径，然后加载全部 Commission 组件。

REGRESSION_ROOT = File.expand_path("..", __dir__)
WORKSPACE_ROOT = File.expand_path("../..", REGRESSION_ROOT)

$LOAD_PATH.unshift(File.join(WORKSPACE_ROOT, "lib"))
$LOAD_PATH.unshift(File.join(REGRESSION_ROOT, "lib"))

require "fileutils"
require "json"
require "date"

# 终端可能在最小 locale（LANG 未设置）下重跑；夹具与断言全部是 UTF-8 中文，
# 统一默认外部编码，避免 bare File.read 以 US-ASCII 解析而报 InvalidByteSequence。
Encoding.default_external = Encoding::UTF_8

require "commission"

RUN_DIR = ENV.fetch("COMMISSION_RUN_DIR", File.join(REGRESSION_ROOT, ".run"))
FileUtils.mkdir_p(RUN_DIR)

FIXTURE_DIR = File.join(REGRESSION_ROOT, "fixtures")
CASE_DIR = File.join(FIXTURE_DIR, "case-62921")
GENERATED_DIR = File.join(FIXTURE_DIR, "generated")

RSpec.configure do |config|
  config.expect_with :rspec do |expectations|
    expectations.include_chain_clauses_in_custom_matcher_descriptions = true
  end

  config.mock_with :rspec do |mocks|
    mocks.verify_partial_doubles = true
  end

  config.shared_context_metadata_behavior = :apply_to_host_groups
  config.filter_run_when_matching :focus
  config.example_status_persistence_file_path = File.join(RUN_DIR, "examples.txt")

  config.default_formatter = "progress" if $stdout.tty?
end

module Commission
  module SpecHelpers
    def fixture_path(*parts)
      File.join(FIXTURE_DIR, *parts)
    end

    def case_fixture_path(name)
      File.join(CASE_DIR, name)
    end

    def generated_fixture_path(name)
      File.join(GENERATED_DIR, name)
    end

    def run_output_path(*parts)
      dir = File.join(RUN_DIR, "artifacts", self.class.metadata[:description].to_s.gsub(/[^A-Za-z0-9_.-]+/, "_"))
      FileUtils.mkdir_p(dir)
      File.join(dir, *parts)
    end

    def load_expected_case
      JSON.parse(File.read(case_fixture_path("expected_62921.json")))
    end

    def load_generated_manifest
      JSON.parse(File.read(generated_fixture_path("manifest_10000.json")))
    end

    def load_case_scenario
      Commission::Scenario.new(
        case_dir: CASE_DIR,
        output_dir: File.join(RUN_DIR, "scenario-62921")
      ).run!
    end

    # 把预期台账里的一条回执（坐标 + 视图下标）展开成与实际签名同构的哈希。
    def expected_receipt_signatures(checkpoint, format)
      segment = Commission::Schemas.inner_segment(format).to_s
      checkpoint["receipts"].map do |entry|
        {
          "uid" => entry["uid"],
          "field" => entry["field"],
          "kind" => entry["kind"],
          "raw_path" => [
            "groups", entry["g_index"].to_s, segment, entry["s_index"].to_s, entry["field"]
          ],
          "group_view_index" => entry["g_index"],
          "slot_view_index" => entry["s_index"]
        }
      end
    end

    def actual_receipt_signatures(outcome)
      outcome.receipts.map do |receipt|
        receipt.signature_h.slice(
          "uid", "field", "kind", "raw_path", "group_view_index", "slot_view_index"
        )
      end
    end

    # 每个 uid 的最终状态投影（键均为字符串，可直接与 JSON 台账比较）。
    def normalized_slot_states(grid)
      grid.slots.each_with_object({}) do |slot, acc|
        acc[slot.uid] = {
          "presence" => slot.presence.to_s,
          "verdict" => slot.verdict_present ? slot.verdict.to_s : nil,
          "torque" => slot.torque,
          "supplement_of" => slot.supplement_of,
          "correction_id" => slot.correction_id
        }
      end
    end

    def receipt_tuples(outcome)
      outcome.receipts.map { |r| [r.uid, r.field.to_s, r.kind] }
    end
  end
end

RSpec.configure do |config|
  config.include Commission::SpecHelpers
end
