# frozen_string_literal: true

require_relative "../data_dictionary_regression"
require_relative "world"
require_relative "forensics"
require_relative "scale_catalog"
require_relative "docs_page"

module DDR
  # Runs the complete terminal regression: every clause of the task prompt is
  # represented by one or more named checks against real Dry::Schema
  # Processors.  `Harness.run` returns a Report; the standalone runner prints
  # it and the RSpec spec turns every check into an example.
  class Harness
    include Assertions

    BETA_OK_INPUT = { order_no: "PO-8", items: %w[3 4 9] }.freeze
    ALPHA_STRING_OK_INPUT = { order_no: "PO-2", items: %w[12 34] }.freeze

    attr_reader :report, :metrics

    def initialize
      @report = Report.new
      @metrics = {}
    end

    def self.run
      harness = new
      harness.run_all
      harness.report.finish!
      harness
    end

    def run_all
      %i[
        section_baseline
        section_alpha_mutation
        section_beta_mutation
        section_inheritance_order
        section_receipt_forensics
        section_scale_and_refresh
        section_repeatability
      ].each { |method_name| invoke_section(method_name) }
      @report.metrics.merge!(@metrics)
    end

    def invoke_section(method_name)
      send(method_name)
    rescue StandardError => error
      check("SECTION", "#{method_name} 区段初始化/执行异常") do
        raise CheckFailure, "#{error.class}: #{error.message}\n#{error.backtrace.first(6).join("\n")}"
      end
    end

    private

    def check(section, name)
      check = Check.new(section: section, name: name) do
        yield
      end
      check.run!
      @report.add(check)
      check
    end

    def error_map(result)
      Canonical.receipt_errors(result)
    end

    def expect_error_map(result, expected, label)
      actual = error_map(result)
      wanted = Canonical.normalize(expected)
      assert_equal(wanted, actual, label)
    end

    def expect_paths(result, expected, label)
      assert_equal(expected, Canonical.receipt_paths(result), label)
    end

    def type_inspect(processor, key)
      processor.types[key].inspect
    end

    # ------------------------------------------------------------------
    # S1: baseline inconsistency between the dictionary and both entries
    # ------------------------------------------------------------------
    def section_baseline
      section = "S1 数据字典基线：父定义→两条分支→同一入口"
      world = World.new

      check(section, "同一逻辑入口 :invoice_items 下注册了两个真实 Processor 分支") do
        assert_equal Headline::ENTRY_KEY, world.registry.generations_for(Headline::ENTRY_KEY).first.entry_key
        alpha = world.current(Headline::PROFILE_ALPHA)
        beta = world.current(Headline::PROFILE_BETA)
        assert_kind_of Dry::Schema::Processor, alpha.processor
        assert_kind_of Dry::Schema::Processor, beta.processor
        assert_equal 2, world.registry.size
      end

      check(section, "父定义字典把 :items 声明为字符串数组（字典规则证据）") do
        parent_plan = EntryPlan.new(entry_key: :parent_only, profile: :p, chain: [Headline::FRAGMENT_PARENT])
        parent = world.compiler.processor_for_plan(world.dictionary, parent_plan)
        parent_result = parent.call(Headline::COMMON_INPUT)
        assert parent_result.success?, parent_result.errors.to_h.inspect
        assert_equal %w[1 2 3], parent_result.to_h[:items]
        assert_equal [String, String, String], parent_result.to_h[:items].map(&:class)
        assert_include type_inspect(parent, :items), "Nominal<String>", "parent array member type"
      end

      check(section, "分支 A 沿父定义进入同一入口，却把同一数组读成整数类型") do
        alpha = world.current(Headline::PROFILE_ALPHA)
        result = alpha.call(Headline::COMMON_INPUT)
        assert result.success?, result.errors.to_h.inspect
        assert_equal [1, 2, 3], result.to_h[:items]
        assert_equal [Integer, Integer, Integer], result.to_h[:items].map(&:class)
        assert_include type_inspect(alpha.processor, :items), "Nominal<Integer", "alpha array member type"
      end

      check(section, "分支 A 的类型失败回执路径与原件下标对齐") do
        alpha = world.current(Headline::PROFILE_ALPHA)
        result = alpha.call(Headline::ALPHA_TYPE_INPUT)
        assert result.failure?
        expect_error_map(result, { items: { 1 => ["must be an integer"] } }, "alpha type receipt")
        expect_paths(result, [[:items, 1]], "alpha type path")
        assert_equal "bad", Headline::ALPHA_TYPE_INPUT[:items][1]
        assert_equal [10, "bad", 20], result.to_h[:items]
      end

      check(section, "分支 B 的过滤使返回数组比原数组少项目（4→3，丢弃 junk）") do
        beta = world.current(Headline::PROFILE_BETA)
        result = beta.call(Headline::BETA_SHIFT_INPUT)
        assert_equal 4, Headline::BETA_SHIFT_INPUT[:items].length
        assert_equal [10, 0, 30], result.to_h[:items]
        assert_equal 3, result.to_h[:items].length
        assert_equal "junk", Headline::BETA_SHIFT_INPUT[:items][1]
      end

      check(section, "分支 B 的失败回执因过滤重排而对不上原件下标") do
        beta = world.current(Headline::PROFILE_BETA)
        result = beta.call(Headline::BETA_SHIFT_INPUT)
        expect_error_map(result, { items: { 1 => ["must be greater than 0"] } }, "beta shift receipt")
        expect_paths(result, [[:items, 1]], "beta shift path")
        receipt = Receipt.new(
          id: "inline-beta-shift", level: :bare_map, errors_map: nil, texts: [],
          paths: Canonical.receipt_paths(result), input: Headline::BETA_SHIFT_INPUT
        )
        alignment = ReceiptAlignment.inspect(
          receipt,
          Headline::BETA_SHIFT_INPUT,
          result.to_h,
          Headline::BETA_SHIFT_KEEP_MAP
        )
        row = alignment.first
        assert row, "alignment row expected"
        assert_equal true, row[:shifted]
        assert_equal "junk", row[:value_at_receipt_path_in_original]
        assert_equal [:items, 2], row[:reindexed_original_path]
      end

      check(section, "两份实例对常见来件返回故意相同的正常结果 [1,2,3]") do
        alpha_out = world.current(Headline::PROFILE_ALPHA).call(Headline::COMMON_INPUT).to_h
        beta_out = world.current(Headline::PROFILE_BETA).call(Headline::COMMON_INPUT).to_h
        expected = { order_no: "PO-7", items: [1, 2, 3] }
        assert_equal expected, alpha_out
        assert_equal expected, beta_out
      end

      check(section, "相同常见值不代表规则相同：解析指纹与行为契约均不同") do
        alpha = world.current(Headline::PROFILE_ALPHA)
        beta = world.current(Headline::PROFILE_BETA)
        assert alpha.spec_fingerprint != beta.spec_fingerprint
        assert alpha.behavior_fingerprint != beta.behavior_fingerprint
      end

      check(section, "说明页仅凭常见结果发布“两分支都切到新规则”的一致结论") do
        page = DocsPage.build(world)
        assert page.parity_confirmed?
        markdown = page.render_markdown
        assert_include markdown, "parity confirmed"
        assert_include markdown, Headline::ENTRY_KEY.to_s
      end

      check(section, "独立审计用判别来件推翻说明页的 parity/迁移结论") do
        findings = DocsAudit.new(world).audit
        assert_equal 1, findings.size
        finding = findings.first
        assert_equal false, finding.supported
        evidence = finding.evidence
        assert_equal true, evidence[:common_outputs_equal]
        assert_equal true, evidence[:spec_fingerprints][:differ]
        assert_equal true, evidence[:type_probe_diverges]
        assert_equal true, evidence[:shift_probe_diverges]
      end
    end

    # ------------------------------------------------------------------
    # S2: change branch A alone, then verify every Processor dimension and
    # the retained old alpha instance.
    # ------------------------------------------------------------------
    def section_alpha_mutation
      section = "S2 单独更改分支 A（类型分支）后的逐 Processor 核对"
      world = World.new
      alpha_v1 = world.current(Headline::PROFILE_ALPHA)
      beta_v1 = world.current(Headline::PROFILE_BETA)
      beta_processor_id = beta_v1.processor.object_id
      alpha_caller = world.alpha_caller

      check(section, "更改前旧 alpha v1 对 [1,0,3] 成功（仅有 integer 类型规则）") do
        result = alpha_v1.call(Headline::ALPHA_ZERO_INPUT)
        assert result.success?, result.errors.to_h.inspect
        assert_equal [1, 0, 3], result.to_h[:items]
      end

      check(section, "执行分支 A 单独更改：integer 读取改为 string+数字格式") do
        world.change_alpha_to_string_format!
        alpha_v2 = world.current(Headline::PROFILE_ALPHA)
        assert alpha_v2 != alpha_v1
        assert alpha_v2.processor.object_id != alpha_v1.processor.object_id
        assert_equal 2, world.generations_for(Headline::PROFILE_ALPHA).size
        assert_include alpha_v2.revision_label, "v2"
      end

      check(section, "更改后 alpha 的类型维度：常见来件输出字符串数组") do
        alpha_v2 = world.current(Headline::PROFILE_ALPHA)
        result = alpha_v2.call(Headline::COMMON_INPUT)
        assert result.success?, result.errors.to_h.inspect
        assert_equal %w[1 2 3], result.to_h[:items]
        assert_equal [String, String, String], result.to_h[:items].map(&:class)
        assert_include type_inspect(alpha_v2.processor, :items), "Nominal<String>"
      end

      check(section, "更改后 alpha 的过滤维度：无裁剪，原数组 3 项全部返回") do
        alpha_v2 = world.current(Headline::PROFILE_ALPHA)
        result = alpha_v2.call(Headline::ALPHA_TYPE_INPUT)
        assert_equal 3, result.to_h[:items].length
        assert_include result.to_h[:items], "bad"
      end

      check(section, "更改后 alpha 的失败路径：非法格式落在原下标 [:items,1]") do
        alpha_v2 = world.current(Headline::PROFILE_ALPHA)
        result = alpha_v2.call(Headline::ALPHA_TYPE_INPUT)
        assert result.failure?
        expect_error_map(result, { items: { 1 => ["is in invalid format"] } }, "alpha v2 format receipt")
        expect_paths(result, [[:items, 1]], "alpha v2 format path")
      end

      check(section, "更改后 alpha 的值：格式合法来件成功且保留字符串值") do
        alpha_v2 = world.current(Headline::PROFILE_ALPHA)
        result = alpha_v2.call(ALPHA_STRING_OK_INPUT)
        assert result.success?, result.errors.to_h.inspect
        assert_equal %w[12 34], result.to_h[:items]
      end

      check(section, "分支 B 未被更改：Processor 对象、过滤与失败回执保持不变") do
        beta_now = world.current(Headline::PROFILE_BETA)
        assert_equal beta_processor_id, beta_now.processor.object_id
        assert_equal beta_v1.id, beta_now.id
        assert_equal 1, world.generations_for(Headline::PROFILE_BETA).size
        result = beta_now.call(Headline::BETA_SHIFT_INPUT)
        expect_error_map(result, { items: { 1 => ["must be greater than 0"] } }, "beta isolation receipt")
        assert_equal [10, 0, 30], result.to_h[:items]
      end

      check(section, "仍在使用的旧 alpha v1 实例保留原始类型失败回执") do
        assert_equal alpha_v1.id, alpha_caller.generation.id
        assert_include world.registry.generations, alpha_v1
        old_result = alpha_caller.call(Headline::ALPHA_TYPE_INPUT)
        assert_equal ["must be an integer"], old_result.errors.map(&:text)
        new_result = world.current(Headline::PROFILE_ALPHA).call(Headline::ALPHA_TYPE_INPUT)
        assert_equal ["is in invalid format"], new_result.errors.map(&:text)
      end

      check(section, "进程内仍保留先前编译的多个入口世代（alpha v1/v2 + beta v1）") do
        assert_equal 3, world.registry.size
        assert_equal 2, world.registry.callers.size
        caller_names = world.registry.callers.map(&:name)
        assert_include caller_names, "legacy-caller-#{Headline::PROFILE_ALPHA}-v1"
        assert_include caller_names, "legacy-caller-#{Headline::PROFILE_BETA}-v1"
      end
    end

    # ------------------------------------------------------------------
    # S3: change branch B alone and verify all dimensions + old beta.
    # ------------------------------------------------------------------
    def section_beta_mutation
      section = "S3 单独更改分支 B（过滤分支）后的逐 Processor 核对"
      world = World.new
      beta_v1 = world.current(Headline::PROFILE_BETA)
      alpha_v1 = world.current(Headline::PROFILE_ALPHA)
      alpha_processor_id = alpha_v1.processor.object_id
      beta_caller = world.beta_caller

      check(section, "更改前旧 beta v1 对严格探针的回执：gt0 仅在重排下标 2 失败") do
        result = beta_v1.call(Headline::BETA_STRICT_INPUT)
        assert_equal [10, 1, 0, 30], result.to_h[:items]
        expect_error_map(result, { items: { 2 => ["must be greater than 0"] } }, "beta v1 strict receipt")
        expect_paths(result, [[:items, 2]], "beta v1 strict path")
      end

      check(section, "执行分支 B 单独更改：逐元素阈值 gt 0 -> gt 2") do
        world.change_beta_threshold!(gt: 2)
        beta_v2 = world.current(Headline::PROFILE_BETA)
        assert beta_v2 != beta_v1
        assert beta_v2.processor.object_id != beta_v1.processor.object_id
        assert_equal 2, world.generations_for(Headline::PROFILE_BETA).size
        assert_include beta_v2.revision_label, "v2-beta-gt-2"
      end

      check(section, "更改后 beta 的类型维度：仍为 params 整数数组") do
        beta_v2 = world.current(Headline::PROFILE_BETA)
        result = beta_v2.call(BETA_OK_INPUT)
        assert result.success?, result.errors.to_h.inspect
        assert_equal [3, 4, 9], result.to_h[:items]
        assert_equal [Integer, Integer, Integer], result.to_h[:items].map(&:class)
        assert_include type_inspect(beta_v2.processor, :items), "Nominal<Integer"
      end

      check(section, "更改后 beta 的过滤维度：仍按同一策略少返回项目（5→4）") do
        beta_v2 = world.current(Headline::PROFILE_BETA)
        result = beta_v2.call(Headline::BETA_STRICT_INPUT)
        assert_equal 5, Headline::BETA_STRICT_INPUT[:items].length
        assert_equal [10, 1, 0, 30], result.to_h[:items]
        assert_equal 4, result.to_h[:items].length
      end

      check(section, "更改后 beta 的失败路径：两个小值在重排下标 1、2 同时失败") do
        beta_v2 = world.current(Headline::PROFILE_BETA)
        result = beta_v2.call(Headline::BETA_STRICT_INPUT)
        assert result.failure?
        expect_error_map(
          result,
          { items: { 1 => ["must be greater than 2"], 2 => ["must be greater than 2"] } },
          "beta v2 strict receipt"
        )
        expect_paths(result, [[:items, 1], [:items, 2]], "beta v2 strict paths")
      end

      check(section, "更改后失败回执可借过滤证据映射回原件下标 2、3") do
        beta_v2 = world.current(Headline::PROFILE_BETA)
        result = beta_v2.call(Headline::BETA_STRICT_INPUT)
        alignment = ReceiptAlignment.inspect(
          Receipt.new(id: "tmp", level: :bare_map, errors_map: nil, texts: [],
                      paths: Canonical.receipt_paths(result), input: Headline::BETA_STRICT_INPUT),
          Headline::BETA_STRICT_INPUT,
          result.to_h,
          Headline::BETA_STRICT_KEEP_MAP
        )
        mapped = alignment.map { |row| row[:reindexed_original_path] }
        assert_equal [[:items, 2], [:items, 3]], mapped
      end

      check(section, "更改后 beta 的值：满足 gt2 的来件成功返回 coerced 值") do
        beta_v2 = world.current(Headline::PROFILE_BETA)
        result = beta_v2.call(BETA_OK_INPUT)
        assert result.success?, result.errors.to_h.inspect
        assert_equal [3, 4, 9], result.to_h[:items]
      end

      check(section, "分支 A 未被更改：Processor 与 integer 类型回执保持不变") do
        alpha_now = world.current(Headline::PROFILE_ALPHA)
        assert_equal alpha_processor_id, alpha_now.processor.object_id
        assert_equal 1, world.generations_for(Headline::PROFILE_ALPHA).size
        result = alpha_now.call(Headline::BETA_STRICT_INPUT)
        expect_error_map(result, { items: { 1 => ["must be an integer"] } }, "alpha isolation receipt")
      end

      check(section, "仍在使用的旧 beta v1 实例保留 gt0 原始回执") do
        assert_equal beta_v1.id, beta_caller.generation.id
        old_result = beta_caller.call(Headline::BETA_STRICT_INPUT)
        expect_error_map(old_result, { items: { 2 => ["must be greater than 0"] } }, "old beta receipt")
        new_result = world.current(Headline::PROFILE_BETA).call(Headline::BETA_STRICT_INPUT)
        expect_error_map(
          new_result,
          { items: { 1 => ["must be greater than 2"], 2 => ["must be greater than 2"] } },
          "new beta receipt"
        )
      end

      check(section, "进程内保留 alpha v1 与 beta v1/v2 共三个入口世代") do
        assert_equal 3, world.registry.size
        assert_include world.registry.generations, beta_v1
      end
    end

    # ------------------------------------------------------------------
    # S4: adjustable inheritance order, duplicate names, same-name paths
    # ------------------------------------------------------------------
    def section_inheritance_order
      section = "S4 夹具：可调继承次序、重名输入与同名路径"

      check(section, "次序 :override_last 下分支键覆盖父键（alpha=integer）") do
        world = World.new(order_profile: :override_last)
        result = world.current(Headline::PROFILE_ALPHA).call(Headline::ALPHA_TYPE_INPUT)
        expect_error_map(result, { items: { 1 => ["must be an integer"] } }, "override-last alpha")
      end

      check(section, "次序 :parent_last 下父键覆盖分支键（alpha 回退为 string 数组）") do
        world = World.new(order_profile: :parent_last)
        alpha = world.current(Headline::PROFILE_ALPHA)
        result = alpha.call(Headline::ALPHA_TYPE_INPUT)
        assert result.success?, result.errors.to_h.inspect
        assert_equal %w[10 bad 20], result.to_h[:items]
        assert_equal [String, String, String], result.to_h[:items].map(&:class)
        assert type_inspect(alpha.processor, :items).include?("Nominal<String>")
      end

      check(section, "次序反转后 beta 的父键规则胜出，但分支过滤回调仍合并执行（4 项探针→3 项字符串）") do
        world = World.new(order_profile: :parent_last)
        beta = world.current(Headline::PROFILE_BETA)
        result = beta.call(Headline::BETA_SHIFT_INPUT)
        assert result.success?, result.errors.to_h.inspect
        assert_equal %w[10 0 30], result.to_h[:items]
        assert_equal [String, String, String], result.to_h[:items].map(&:class)
      end

      check(section, "继承次序是夹具参数：两种次序下同一入口的解析指纹不同") do
        first = World.new(order_profile: :override_last).current(Headline::PROFILE_ALPHA)
        reversed = World.new(order_profile: :parent_last).current(Headline::PROFILE_ALPHA)
        assert first.spec_fingerprint != reversed.spec_fingerprint
      end

      check(section, "三重名键排列 [string, integer_array, float]：最后 f_float 胜出") do
        matrix = OrderMatrix.duplicate_key_permutation(%i[f_string f_integer_array f_float])
        ok = matrix[:processor].call(dup: "1.5")
        assert ok.success?, ok.errors.to_h.inspect
        assert_equal 1.5, ok.to_h[:dup]
        bad = matrix[:processor].call(dup: "abc")
        expect_error_map(bad, { dup: ["must be a float"] }, "float winner invalid")
      end

      check(section, "三重名键排列 [float, integer_array, string]：最后 f_string 胜出") do
        matrix = OrderMatrix.duplicate_key_permutation(%i[f_float f_integer_array f_string])
        ok = matrix[:processor].call(dup: "abc")
        assert ok.success?, ok.errors.to_h.inspect
        assert_equal "abc", ok.to_h[:dup]
        missing = matrix[:processor].call({})
        expect_error_map(missing, { dup: ["is missing"] }, "string winner missing")
      end

      check(section, "三重名键排列 [string, float, integer_array]：最后 f_integer_array 胜出") do
        matrix = OrderMatrix.duplicate_key_permutation(%i[f_string f_float f_integer_array])
        result = matrix[:processor].call(dup: %w[1 x])
        expect_error_map(result, { dup: { 1 => ["must be an integer"] } }, "integer array winner")
      end

      check(section, "不同路径上的同名字段 :name 回执路径互不混淆") do
        processor = OrderMatrix.same_name_different_paths_processor
        top_bad = processor.call(name: "", customer: { name: "Acme" })
        expect_paths(top_bad, [[:name]], "top-level name path")
        nested_bad = processor.call(name: "TOP", customer: { name: "" })
        expect_paths(nested_bad, [[:customer, :name]], "nested name path")
        both_bad = processor.call(name: "", customer: { name: "" })
        paths = Canonical.receipt_paths(both_bad)
        assert_include paths, [:name]
        assert_include paths, [:customer, :name]
      end
    end

    # ------------------------------------------------------------------
    # S5: historical receipt restorability without real rule evidence
    # ------------------------------------------------------------------
    def section_receipt_forensics
      section = "S5 历史回执取证：缺少真实规则证据时哪些回执无法还原"
      lab = ForensicLab.build
      rows = lab[:rows].each_with_object({}) { |row, acc| acc[row[:id]] = row }
      @metrics[:forensic_rows] = lab[:rows].map do |row|
        { id: row[:id], status: row[:status].to_s, matches: row[:matches], note: row[:note] }
      end

      check(section, "FR-01 带规则证据的 alpha 回执可由证据重编译并精确复现") do
        assert_equal :verified, rows["FR-01"][:status]
      end

      check(section, "FR-02 带证据的 beta 移位回执可验证，且对齐出原件下标 [:items,2]") do
        assert_equal :verified, rows["FR-02"][:status]
        alignment = rows["FR-02"][:alignment].first
        assert_equal [:items, 2], alignment[:reindexed_original_path]
      end

      check(section, "FR-03 已淘汰 legacy max_size 回执仅凭封存证据即可还原") do
        assert_equal :verified, rows["FR-03"][:status]
      end

      check(section, "FR-04 裸 alpha 回执在现行候选中唯一指向 alpha@override_last") do
        row = rows["FR-04"]
        assert_equal :unique, row[:status]
        assert_equal ["world:invoice_items:typed_array@override_last"], row[:matches]
      end

      check(section, "FR-05 裸 beta 回执唯一匹配过滤分支，但原件定位仍依赖过滤规则证据") do
        row = rows["FR-05"]
        assert_equal :unique, row[:status]
        assert_equal ["world:invoice_items:pruned_array@override_last"], row[:matches]
        alignment = row[:alignment].first
        assert_equal true, alignment[:shifted]
        assert_equal [:items, 2], alignment[:reindexed_original_path]
      end

      check(section, "FR-06 裸 legacy 回执在所有现行 Processor 中无匹配：无证据即不可还原") do
        row = rows["FR-06"]
        assert_equal :unresolved, row[:status]
        assert_equal [], row[:matches]
      end

      check(section, "FR-07 通用缺失回执被 4 个继承/分支候选同时复现：无法唯一归属规则") do
        row = rows["FR-07"]
        assert_equal :ambiguous, row[:status]
        assert_equal 4, row[:matches].size
      end

      check(section, "FR-08 仅存文本的回执证据不足，且同一文案可由 5 个候选产生") do
        row = rows["FR-08"]
        assert_equal :insufficient_evidence, row[:status]
        assert_equal 5, row[:matches].size
      end

      check(section, "不可还原清单被精确锁定为 FR-06（无候选）与 FR-08（仅文本），FR-07 归属歧义") do
        irreducible = lab[:rows].select { |row| %i[unresolved insufficient_evidence].include?(row[:status]) }.map { |row| row[:id] }
        assert_equal %w[FR-06 FR-08], irreducible
        ambiguous = lab[:rows].select { |row| row[:status] == :ambiguous }.map { |row| row[:id] }
        assert_equal %w[FR-07], ambiguous
      end
    end

    # ------------------------------------------------------------------
    # S6: 520 real entries, dependency-aware local refresh, compile budget
    # ------------------------------------------------------------------
    def section_scale_and_refresh
      section = "S6 520+ 实际入口：共享父定义、差异化覆写与局部刷新性能"
      catalog = ScaleCatalog.new

      check(section, "实际 Processor 入口数量 >= 500（E000..E519 共 520 个真实编译实例）") do
        assert_equal Scale::ENTRY_COUNT, catalog.plans.size
        assert_equal Scale::ENTRY_COUNT, catalog.registry.size
        entry_keys = catalog.plans.map(&:entry_key)
        assert_equal 520, entry_keys.uniq.size
        catalog.registry.generations.each do |generation|
          assert_kind_of Dry::Schema::Processor, generation.processor
        end
        @metrics[:scale_entries] = catalog.plans.size
      end

      check(section, "520 个入口共享 6 个父定义与刷新目标父片段，且各有不同覆写片段") do
        Scale::PARENT_COUNT.times { |index| assert catalog.dictionary.has?(:"sp#{index}") }
        assert catalog.dictionary.has?(Scale::TARGET_ID)
        Scale::ENTRY_COUNT.times { |index| assert catalog.dictionary.has?(:"ov#{index}") }
        override_fragments = Scale.plans.map { |plan| catalog.dictionary.fetch(plan.chain.last) }
        assert_equal 520, override_fragments.map(&:fingerprint).uniq.size
      end

      check(section, "520 个真实 Processor 对各自合法来件全部成功（夹具自洽）") do
        failures = catalog.smoke_all_valid_inputs
        assert_equal [], failures.first(5), "smoke failures: #{failures.size} e.g. #{failures.first.inspect[0, 400]}"
        assert_equal 0, failures.size
      end

      group_counts = {
        target: (0...Scale::ENTRY_COUNT).count { |i| Scale.target_group?(i) },
        shadow: (0...Scale::ENTRY_COUNT).count { |i| Scale.shadow_group?(i) },
        untouched: (0...Scale::ENTRY_COUNT).count { |i| !Scale.target_group?(i) && !Scale.shadow_group?(i) }
      }
      @metrics[:scale_groups] = group_counts

      check(section, "依赖分组精确：65 个 live 依赖、65 个同名覆写遮蔽、390 个无依赖") do
        assert_equal({ target: 65, shadow: 65, untouched: 390 }, group_counts)
      end

      baseline_e0 = catalog.entry_generation(0)
      id_e0_before = catalog.entry_generation(0).processor.object_id
      id_e1_before = catalog.entry_generation(1).processor.object_id
      id_e2_before = catalog.entry_generation(2).processor.object_id

      benchmark = nil
      check(section, "执行规模基准：同进程全量重建 520 入口并驱动依赖感知局部刷新") do
        benchmark = catalog.benchmark_refresh
        @metrics[:scale_refresh_counts] = benchmark[:functional].counts
        @metrics[:scale_full_rebuild_ms] = benchmark[:full_ms]
        @metrics[:scale_local_refresh_ms] = benchmark[:local_ms]
        @metrics[:scale_timing_ratio] = benchmark[:ratio]
        @metrics[:scale_local_times_ms] = benchmark[:local_times_ms]
        assert_equal 520, catalog.plans.size
      end

      counts = benchmark[:functional].counts

      check(section, "局部刷新决策：仅 65 个依赖变更且解析规则真正变化的实例重算") do
        assert_equal(
          { total: 520, dependent: 130, recompiled: 65, skipped_unchanged: 65, untouched: 390 },
          counts
        )
      end

      check(section, "被同名覆写遮蔽的 65 个实例跳过编译且 Processor 对象保持不变") do
        assert_equal id_e1_before, catalog.entry_generation(1).processor.object_id
        assert_equal 1, catalog.registry.generations_for(:"E001").size
      end

      check(section, "无依赖的 390 个实例完全不受影响（对象不变）") do
        assert_equal id_e2_before, catalog.entry_generation(2).processor.object_id
        assert_equal 1, catalog.registry.generations_for(:"E002").size
      end

      check(section, "行为需要重算的 E000 已替换为新 Processor，旧世代仍被进程保留") do
        assert catalog.entry_generation(0).processor.object_id != id_e0_before
        assert_include catalog.registry.generations, baseline_e0
        assert catalog.registry.size > Scale::ENTRY_COUNT
      end

      check(section, "刷新后 E000 的行为确实重算：gt0 旧实例接受 target_metric=3，gt5 新实例拒绝") do
        resolved_now = catalog.dictionary.resolve(catalog.plans[0])
        input = Scale::InputFactory.valid_input(resolved_now)
        input[:target_metric] = 3
        old_result = baseline_e0.call(input)
        assert old_result.success?, old_result.errors.to_h.inspect
        new_result = catalog.entry_generation(0).call(input)
        expect_error_map(new_result, { target_metric: ["must be greater than 5"] }, "E000 new gt5 receipt")
      end

      check(section, "编译耗时：局部刷新最佳耗时低于同进程全量重建的一半") do
        full_ms = benchmark[:full_ms]
        local_ms = benchmark[:local_ms]
        assert local_ms < full_ms, "local #{local_ms}ms >= full #{full_ms}ms"
        assert benchmark[:ratio] < 0.5,
               "timing ratio #{benchmark[:ratio]} (local=#{local_ms}ms full=#{full_ms}ms) is not below 0.5"
        structural_ratio = 65.0 / 520.0
        assert structural_ratio < 0.5
      end
    end

    # ------------------------------------------------------------------
    # S7: repeatability / determinism across independent in-process builds
    # ------------------------------------------------------------------
    def section_repeatability
      section = "S7 终端可重复执行：独立构建的回执完全一致"

      check(section, "两次独立构建的基线世界对判别来件产生逐字节一致的回执") do
        build_receipt_signature = lambda do
          world = World.new
          [
            Canonical.json(Canonical.receipt_errors(world.current(Headline::PROFILE_ALPHA).call(Headline::ALPHA_TYPE_INPUT))),
            Canonical.json(Canonical.receipt_errors(world.current(Headline::PROFILE_BETA).call(Headline::BETA_SHIFT_INPUT))),
            Canonical.json(world.current(Headline::PROFILE_ALPHA).call(Headline::COMMON_INPUT).to_h),
            Canonical.json(world.current(Headline::PROFILE_BETA).call(Headline::COMMON_INPUT).to_h)
          ]
        end
        first = build_receipt_signature.call
        second = build_receipt_signature.call
        assert_equal first, second
      end
    end
  end
end
