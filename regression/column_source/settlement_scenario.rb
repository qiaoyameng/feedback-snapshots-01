# frozen_string_literal: true

module ColumnSourceRegression
  # Local fixture vocabulary for the daily-settlement UNION ALL regression.
  #
  # Two tables, two rows each. The refund table's two dates *cross*: for the
  # first batch the posting day is earlier than the refund-occurrence day, for
  # the second batch it is later. That crossing is what makes swapping the
  # refund branch's second and third expressions observable in real read-back.
  module Fixture
    SHIP_TABLE = "shipment_events"
    REFUND_TABLE = "refund_events"
    REFUND_VIEW = "refund_public_projection"

    BATCH_A = "BATCH-A"
    BATCH_B = "BATCH-B"
    BATCH_NONE = "BATCH-NO-SUCH-BATCH"

    SHIP_ROWS = [
      { "batch_no" => BATCH_A, "shipment_id" => "SHP-0001",
        "shipped_at" => "2026-12-01 08:15:00", "amount_cents" => 10_000 },
      { "batch_no" => BATCH_B, "shipment_id" => "SHP-0002",
        "shipped_at" => "2026-12-04 17:40:00", "amount_cents" => 25_000 }
    ].freeze

    REFUND_ROWS = [
      # 入账时间 2026-12-02 -> posting day 12-02; 退款发生时间 2026-12-03 -> occurrence day 12-03
      { "batch_no" => BATCH_A, "refund_id" => "RFD-0001",
        "posted_at" => "2026-12-02 09:30:00", "refunded_at" => "2026-12-03 16:20:00",
        "amount_cents" => 3_000 },
      # Crossed the other way: posting day 12-03, occurrence day 12-02
      { "batch_no" => BATCH_B, "refund_id" => "RFD-0002",
        "posted_at" => "2026-12-03 11:05:00", "refunded_at" => "2026-12-02 14:50:00",
        "amount_cents" => 7_000 }
    ].freeze

    def self.ddl_script
      <<~SQL
        DROP VIEW IF EXISTS #{REFUND_VIEW};
        DROP TABLE IF EXISTS #{REFUND_TABLE};
        DROP TABLE IF EXISTS #{SHIP_TABLE};

        CREATE TABLE #{SHIP_TABLE} (
          batch_no     TEXT NOT NULL,
          shipment_id  TEXT NOT NULL,
          shipped_at   TEXT NOT NULL,
          amount_cents INTEGER NOT NULL
        );

        CREATE TABLE #{REFUND_TABLE} (
          batch_no     TEXT NOT NULL,
          refund_id    TEXT NOT NULL,
          posted_at    TEXT NOT NULL,
          refunded_at  TEXT NOT NULL,
          amount_cents INTEGER NOT NULL
        );

        INSERT INTO #{SHIP_TABLE} (batch_no, shipment_id, shipped_at, amount_cents) VALUES
          ('#{BATCH_A}', 'SHP-0001', '2026-12-01 08:15:00', 10000),
          ('#{BATCH_B}', 'SHP-0002', '2026-12-04 17:40:00', 25000);

        INSERT INTO #{REFUND_TABLE} (batch_no, refund_id, posted_at, refunded_at, amount_cents) VALUES
          ('#{BATCH_A}', 'RFD-0001', '2026-12-02 09:30:00', '2026-12-03 16:20:00', 3000),
          ('#{BATCH_B}', 'RFD-0002', '2026-12-03 11:05:00', '2026-12-02 14:50:00', 7000);

        -- Deployed view: only the public projection is part of the dictionary
        -- evidence in the view variant. Its body exists in the local file so
        -- the harness can run the "missing evidence" control read-back.
        CREATE VIEW #{REFUND_VIEW} AS
        SELECT batch_no,
               date(posted_at)   AS posted_day,
               date(refunded_at) AS refund_day
        FROM #{REFUND_TABLE};
      SQL
    end
  end

  # Catalog as seen by the data dictionary. Base tables expose full columns;
  # deployed views expose only their public projection and no definition.
  class DictionaryCatalog
    def initialize(gateway)
      @gateway = gateway
      @columns = {}
      @kinds = {}
      @types = {}
    end

    def kind_of(relation)
      @kinds[relation] ||= @gateway.relation_kind(relation)
    end

    def columns_of(relation)
      @columns[relation] ||= @gateway.columns(relation).map { |c| c["name"] }
    end

    def column_type(relation, column)
      cols = @columns[relation] || @gateway.columns(relation)
      (cols.find { |c| c["name"] == column } || {})["type"]
    end

    def definition_available?(relation)
      kind_of(relation) != "view"
    end
  end

  # Builds the daily-settlement UNION ALL Dataset for one variant.
  #
  # Positional contract (the regression's subject):
  #   position 1 -> batch_no            (separate filter field)
  #   position 2 -> merged settlement day (outer from_self renames it)
  #   position 3 -> auxiliary date
  #
  # +refund_order+:
  #   :posting_second      -> refund pos2 = date(posted_at)  (入账时间取日, baseline)
  #   :occurrence_second   -> refund pos2 = date(refunded_at) (退款发生日, swapped)
  # +refund_source+: :table uses refund_events; :view uses the deployed
  #   public projection refund_public_projection in occurrence-first order.
  class SettlementQuery
    attr_reader :outer_alias, :batch_param

    def initialize(sequel_db, refund_source: :table,
                   refund_order: :posting_second,
                   outer_alias: "settle_day",
                   batch_param: Fixture::BATCH_A)
      @db = sequel_db
      @refund_source = refund_source
      @refund_order = refund_order
      @outer_alias = outer_alias.to_s
      @batch_param = batch_param
    end

    # Shipping branch: position 2 is the dispatch time taken as a day.
    def shipping_arm
      @db[Fixture::SHIP_TABLE.to_sym].select(
        :batch_no,
        Sequel.function(:date, :shipped_at).as(:day),
        Sequel.as(nil, :refund_day)
      )
    end

    # Refund branch: the two date expressions live at positions 2 and 3 and
    # may be swapped without changing the positional output labels.
    def refund_arm
      if @refund_source == :view
        view = Sequel[Fixture::REFUND_VIEW.to_sym]
        @db[Fixture::REFUND_VIEW.to_sym].select(
          :batch_no,
          view[:refund_day].as(:day),
          view[:posted_day].as(:refund_day)
        )
      else
        second, third = table_refund_position_expressions
        @db[Fixture::REFUND_TABLE.to_sym].select(:batch_no, second, third)
      end
    end

    def union_dataset
      shipping_arm.union(refund_arm, all: true, from_self: false)
    end

    # The query under test: raw UNION ALL wrapped once by the outer from_self,
    # the merged second column renamed to +outer_alias+, filtered by the
    # separately projected batch field, then grouped by the merged day.
    def build
      grouped_outer(union_dataset.from_self(alias: :settled))
    end

    # Same semantics but through Sequel's default union auto-wrap (an extra
    # SELECT * FROM (...) AS t1 layer), to prove the tracer peels nesting.
    def build_default_wrapped
      grouped_outer(shipping_arm.union(refund_arm, all: true).from_self(alias: :settled))
    end

    private

    def table_refund_position_expressions
      case @refund_order
      when :posting_second
        [Sequel.function(:date, :posted_at).as(:day),
         Sequel.function(:date, :refunded_at).as(:refund_day)]
      when :occurrence_second
        [Sequel.function(:date, :refunded_at).as(:day),
         Sequel.function(:date, :posted_at).as(:refund_day)]
      else
        raise ArgumentError, "unknown refund_order: #{@refund_order.inspect}"
      end
    end

    def grouped_outer(outer)
      outer.where(Sequel[:settled][:batch_no] => @batch_param)
           .select(
             Sequel[:settled][:day].as(@outer_alias.to_sym),
             Sequel.function(:count, Sequel.lit("*")).as(:txn_count)
           )
           .group(Sequel[:settled][:day])
    end
  end

  class AssertionFailure < StandardError; end

  Check = Struct.new(:id, :title, :ok, :detail, keyword_init: true)

  class Report
    attr_reader :checks, :observations, :environment

    def initialize(environment)
      @environment = environment
      @checks = []
      @observations = []
    end

    def add_check(id, title, ok, detail = nil)
      @checks << Check.new(id: id, title: title, ok: ok ? true : false, detail: detail)
    end

    def observe(title, text)
      @observations << { "title" => title, "text" => text.to_s }
    end

    def passed?
      @checks.all?(&:ok)
    end

    def failures
      @checks.reject(&:ok)
    end

    def render_text
      out = []
      out << "=" * 78
      out << "Sequel 列来源回归 — 日结 UNION ALL（发货 / 退款）"
      out << "=" * 78
      @environment.each { |key, value| out << "  #{key}: #{value}" }
      out << "-" * 78
      @checks.each do |check|
        out << format("[%s] %s  %s", check.ok ? "PASS" : "FAIL", check.id, check.title)
        if check.detail && !check.detail.empty?
          check.detail.to_s.each_line { |line| out << "       #{line.rstrip}" }
        end
      end
      out << "-" * 78
      out << "检查合计 #{@checks.length}，通过 #{@checks.count(&:ok)}，失败 #{failures.length}"
      out << "=" * 78
      @observations.each do |obs|
        out << ""
        out << "--- 证据: #{obs["title"]} ---"
        out << obs["text"]
      end
      out.join("\n")
    end
  end

  # Runs the whole variant matrix, compares variants against each other and
  # against real SQLite read-back, and collects a Report.
  class SuiteRunner
    def self.run(db_dir: nil)
      new(db_dir: db_dir).run
    end

    def initialize(db_dir: nil)
      @db_dir = db_dir || ENV["COLUMN_SOURCE_REGRESSION_DIR"] ||
                File.join(ColumnSourceRegression::REPO_ROOT.to_s, "tmp", "column-source-regression")
      @report = nil
      @gw = nil
      @tracer = nil
      @catalog = nil
      @sequel_db = nil
    end

    def run
      environment = {
        "ruby" => RUBY_VERSION,
        "sequel" => Sequel::VERSION,
        "sqlite_driver_for_sql_generation" => ColumnSourceRegression::SQLITE_DRIVER.to_s,
        "sqlite_cli" => "pending"
      }
      @report = Report.new(environment)
      begin
        setup_world
        environment["sqlite_cli"] = "#{@gw.cli_path} (#{@gw.sqlite_version})"
        environment["database"] = @gw.db_path
        run_all_checks
      rescue StandardError => e
        @report.add_check("00_runner", "回归运行器自身完成全部场景", false,
                          "#{e.class}: #{e.message}\n#{e.backtrace.first(12).join("\n")}")
      end
      @report
    end

    private

    def setup_world
      FileUtils.mkdir_p(@db_dir)
      db_path = SqliteGateway.create_database_file!(dir: @db_dir)
      @gw = SqliteGateway.new(db_path: db_path)
      @gw.execute_batch(Fixture.ddl_script)
      @catalog = DictionaryCatalog.new(@gw)
      @tracer = ColumnSourceTracer.new(catalog: @catalog)
      # test: false -> never opens a Sequel connection; datasets are used only
      # for SQL generation/AST traversal while the CLI executes the same SQL.
      @sequel_db = Sequel::SQLite::Database.new(database: db_path, test: false)
      engine_version = @gw.query("SELECT sqlite_version() AS v").first["v"]
      @report.observe("SQLite 引擎与库文件",
                      "cli=#{@gw.cli_path}\nengine=#{engine_version}\ndb=#{db_path}\n" \
                      "可复查: sqlite3 -json #{db_path} \"PRAGMA table_info(#{Fixture::REFUND_VIEW});\"")
    end

    def run_all_checks
      scenarios = [
        ["fixture_evidence", method(:check_fixture_evidence)],
        ["rename_variant", method(:check_rename_variant)],
        ["swap_variants", method(:check_swap_variants)],
        ["view_variant", method(:check_view_variant)],
        ["filter_parameters", method(:check_filter_parameters)],
        ["default_wrapped_nesting", method(:check_default_wrapped_nesting)]
      ]
      scenarios.each do |name, scenario|
        scenario.call
      rescue StandardError => e
        @report.add_check("99_#{name}", "场景 #{name} 执行未中断并收集错误", false,
                          "#{e.class}: #{e.message}\n#{e.backtrace.first(12).join("\n")}")
      end
    end

    # -- helpers -----------------------------------------------------------

    def record(id, title)
      yield
    rescue AssertionFailure => e
      @report.add_check(id, title, false, e.message)
    rescue StandardError => e
      @report.add_check(id, title, false,
                        "#{e.class}: #{e.message}\n#{e.backtrace.first(10).join("\n")}")
    else
      @report.add_check(id, title, true)
    end

    def expect(condition, message)
      raise AssertionFailure, message unless condition
    end

    def run_and_trace(query, label)
      dataset = query.build
      sql = dataset.sql
      rows = @gw.query(sql)
      traced = @tracer.trace(dataset)
      @report.observe("生成 SQL / 出组 / 来源 — #{label}",
                     "PARAM batch_no=#{query.batch_param}  OUTER_ALIAS=#{query.outer_alias}\n" \
                     "SQL:\n#{sql}\n\n" \
                     "SQLite 出组 (#{rows.length} 行):\n#{JSON.pretty_generate(rows)}\n\n" \
                     "列来源报告:\n#{JSON.pretty_generate(traced)}")
      [dataset, rows, traced]
    end

    def group_pairs(rows, day_key)
      rows.map { |row| [row.fetch(day_key).to_s, row["txn_count"].to_i] }.sort
    end

    def focus_output(traced, alias_name)
      traced["outputs"].find { |output| output["output"] == alias_name }
    end

    def arm_leaves(focus, arm_index)
      focus["sources"].select { |leaf| leaf["arm_index"] == arm_index }
    end

    def signatures(leaves)
      ColumnSourceTracer.signatures(leaves)
    end

    # Independent decomposition: execute each arm Dataset (with the same
    # batch filter) in real SQLite and merge the position-2 day counts.
    def arm_decomposition_pairs(query)
      predicted = Hash.new(0)
      [query.shipping_arm, query.refund_arm].each do |arm|
        filtered = arm.where(batch_no: query.batch_param)
        rows = @gw.query(filtered.sql)
        @report.observe("分支独立读回 — #{query.class} #{query.outer_alias}/#{query.batch_param}",
                        "#{filtered.sql}\n#{JSON.pretty_generate(rows)}")
        rows.each { |row| predicted[row["day"].to_s] += 1 }
      end
      predicted.sort
    end

    def raw_day_map(table, column)
      sql = "SELECT batch_no, date(#{@gw.quote_identifier(column)}) AS day " \
            "FROM #{@gw.quote_identifier(table)}"
      rows = @gw.query(sql)
      rows.each_with_object({}) { |row, map| map[row["batch_no"]] = row["day"] }
    end

    def raw_filtered_ids(table, id_column, batch)
      sql = "SELECT #{@gw.quote_identifier(id_column)} AS id FROM #{@gw.quote_identifier(table)} " \
            "WHERE batch_no = #{@gw.quote_literal(batch)} ORDER BY id"
      @gw.query(sql).map { |row| row["id"] }
    end

    # -- scenario checks ---------------------------------------------------

    def check_fixture_evidence
      ship_cols = @catalog.columns_of(Fixture::SHIP_TABLE)
      refund_cols = @catalog.columns_of(Fixture::REFUND_TABLE)
      view_cols = @catalog.columns_of(Fixture::REFUND_VIEW)
      @report.observe("目录复查 — 表/视图公开列",
                      "#{Fixture::SHIP_TABLE}: #{ship_cols.inspect}\n" \
                      "#{Fixture::REFUND_TABLE}: #{refund_cols.inspect}\n" \
                      "#{Fixture::REFUND_VIEW} (view): #{view_cols.inspect}\n" \
                      "view definition in local file:\n#{@gw.view_definition(Fixture::REFUND_VIEW)}")

      record("02_catalog_locates_tables_and_view", "真实 SQLite 目录能定位两张原表与部署视图的公开列") do
        expect(@catalog.kind_of(Fixture::SHIP_TABLE) == "table", "发货表类型应为 table")
        expect(@catalog.kind_of(Fixture::REFUND_TABLE) == "table", "退款表类型应为 table")
        expect(@catalog.kind_of(Fixture::REFUND_VIEW) == "view", "投影关系类型应为 view")
        expect(ship_cols.include?("shipped_at") && ship_cols.include?("batch_no"),
               "发货表缺少 shipped_at/batch_no: #{ship_cols.inspect}")
        expect(refund_cols.include?("posted_at") && refund_cols.include?("refunded_at"),
               "退款表缺少 posted_at/refunded_at: #{refund_cols.inspect}")
        expect(view_cols == %w[batch_no posted_day refund_day],
               "视图公开投影应为 batch_no/posted_day/refund_day，实际 #{view_cols.inspect}")
      end

      post_map = raw_day_map(Fixture::REFUND_TABLE, "posted_at")
      occ_map = raw_day_map(Fixture::REFUND_TABLE, "refunded_at")
      ship_map = raw_day_map(Fixture::SHIP_TABLE, "shipped_at")

      record("03_refund_dates_cross", "退款两行的入账日与发生日交叉（交换表达式必须改变出组）") do
        expect(post_map[Fixture::BATCH_A] < occ_map[Fixture::BATCH_A],
               "BATCH-A 应满足入账日 #{post_map[Fixture::BATCH_A]} < 发生日 #{occ_map[Fixture::BATCH_A]}")
        expect(post_map[Fixture::BATCH_B] > occ_map[Fixture::BATCH_B],
               "BATCH-B 应满足入账日 #{post_map[Fixture::BATCH_B]} > 发生日 #{occ_map[Fixture::BATCH_B]}")
        @report.observe("交叉日期读回",
                        "posting(入账) map=#{post_map.inspect}\noccurrence(发生) map=#{occ_map.inspect}\n" \
                        "shipping map=#{ship_map.inspect}")
      end

      record("04_ship_dates_distinct", "发货表两行的发货取日互不相同") do
        expect(ship_map[Fixture::BATCH_A] != ship_map[Fixture::BATCH_B],
               "两个批次的发货日必须不同: #{ship_map.inspect}")
      end
    end

    def check_rename_variant
      base = SettlementQuery.new(@sequel_db, outer_alias: "settle_day", batch_param: Fixture::BATCH_A)
      renamed = SettlementQuery.new(@sequel_db, outer_alias: "day_bucket", batch_param: Fixture::BATCH_A)

      _ds_b, rows_b, traced_b = run_and_trace(base, "基线（第二列外层名 settle_day）")
      _ds_r, rows_r, traced_r = run_and_trace(renamed, "改名变体（第二列外层名 day_bucket）")

      focus_b = focus_output(traced_b, "settle_day")
      focus_r = focus_output(traced_r, "day_bucket")

      record("10_rename_sql_differs_only_in_display_alias", "只换第二列外层显示名：生成 SQL 仅别名 token 不同") do
        sql_b = base.build.sql
        sql_r = renamed.build.sql
        expect(sql_b.include?("AS 'settle_day'"), "基线 SQL 应含外层别名 settle_day")
        expect(sql_r.include?("AS 'day_bucket'"), "改名 SQL 应含外层别名 day_bucket")
        expect(sql_b != sql_r, "两次生成的 SQL 应当不同")
        norm_b = sql_b.gsub("AS 'settle_day'", "AS 'ALIAS'")
        norm_r = sql_r.gsub("AS 'day_bucket'", "AS 'ALIAS'")
        expect(norm_b == norm_r, "归一化显示名后 SQL 必须完全一致\n#{norm_b}\nvs\n#{norm_r}")
      end

      record("11_rename_lineage_source_identity", "外层显示名改变时列来源签名不变（逐臂一致）") do
        sig_b = signatures(focus_b["sources"])
        sig_r = signatures(focus_r["sources"])
        expect(focus_b["output"] == "settle_day" && focus_r["output"] == "day_bucket",
               "两个输出名应分别为 settle_day/day_bucket")
        expect(sig_b == sig_r, "来源签名必须相同:\n#{sig_b.inspect}\nvs\n#{sig_r.inspect}")
        expect(sig_b.any? { |s| s.include?(Fixture::SHIP_TABLE) }, "发货臂精确来源应在签名中")
        expect(sig_b.any? { |s| s.include?(Fixture::REFUND_TABLE) && s.include?("posted_at") },
               "基线退款臂第二列应来自入账时间 posted_at")
      end

      record("12_rename_readback_groups_identical", "改名前后真实 SQLite 出组的日期与计数完全相同") do
        pairs_b = group_pairs(rows_b, "settle_day")
        pairs_r = group_pairs(rows_r, "day_bucket")
        expect(pairs_b == pairs_r, "出组不一致: #{pairs_b.inspect} vs #{pairs_r.inspect}")
      end

      record("13_baseline_outer_matches_arm_decomposition_A", "基线 A：外层分组 == 两个分支 Dataset 独立读回的位置二合并") do
        actual = group_pairs(rows_b, "settle_day")
        predicted = arm_decomposition_pairs(base)
        expect(actual == predicted, "外层出组 #{actual.inspect} != 分支分解 #{predicted.inspect}")
      end

      post_map = raw_day_map(Fixture::REFUND_TABLE, "posted_at")
      ship_map = raw_day_map(Fixture::SHIP_TABLE, "shipped_at")
      raw_pred_a = [[ship_map[Fixture::BATCH_A], 1], [post_map[Fixture::BATCH_A], 1]].sort
      record("14_baseline_groups_match_raw_posting_oracle_A", "基线 A：出组日期等于原表发货取日 + 退款入账取日（独立原表读回预言）") do
        actual = group_pairs(rows_b, "settle_day")
        expect(actual == raw_pred_a, "实际 #{actual.inspect}，原表预言 #{raw_pred_a.inspect}")
      end
    end

    def check_swap_variants
      base_a = SettlementQuery.new(@sequel_db, refund_order: :posting_second, batch_param: Fixture::BATCH_A)
      swap_a = SettlementQuery.new(@sequel_db, refund_order: :occurrence_second, batch_param: Fixture::BATCH_A)
      base_b = SettlementQuery.new(@sequel_db, refund_order: :posting_second, batch_param: Fixture::BATCH_B)
      swap_b = SettlementQuery.new(@sequel_db, refund_order: :occurrence_second, batch_param: Fixture::BATCH_B)

      _db_a, rows_base_a, tr_base_a = run_and_trace(base_a, "基线 A（退款 pos2=入账日）")
      _ds_sa, rows_swap_a, tr_swap_a = run_and_trace(swap_a, "互换 A（退款 pos2=发生日）")
      _db_b, rows_base_b, _tr_base_b = run_and_trace(base_b, "基线 B（退款 pos2=入账日）")
      _ds_sb, rows_swap_b, _tr_swap_b = run_and_trace(swap_b, "互换 B（退款 pos2=发生日）")

      fb_a = focus_output(tr_base_a, "settle_day")
      fs_a = focus_output(tr_swap_a, "settle_day")

      # Variant self-comparison via positional tracing: swapped pos2 refund
      # source must equal baseline pos3 refund source (the expression that
      # moved), without any table-name answer being hand-filled.
      base_union_a = base_a.union_dataset
      base_pos3 = @tracer.trace_position(base_union_a, 2)
      base_pos3_refund = base_pos3.select { |leaf| leaf["arm_index"] == 1 }
      swap_pos2_refund = arm_leaves(fs_a, 1)
      swap_ship = arm_leaves(fs_a, 0)
      base_ship = arm_leaves(fb_a, 0)

      record("20_swap_lineage_refund_slot_tracks_moved_expression",
             "互换退款第二/三表达式后：同名外层列的退款来源改到退款发生日，发货来源不变") do
        expect(signatures(swap_ship) == signatures(base_ship),
               "发货臂来源在互换前后必须不变: #{signatures(base_ship).inspect} vs #{signatures(swap_ship).inspect}")
        expect(signatures(swap_pos2_refund) == signatures(base_pos3_refund),
               "互换后 pos2 退款来源必须等于基线 pos3 退款来源（表达式整体移位）:\n" \
               "swap pos2=#{signatures(swap_pos2_refund).inspect}\nbase pos3=#{signatures(base_pos3_refund).inspect}")
        refund_sig = signatures(swap_pos2_refund).first.to_s
        expect(refund_sig.include?("#{Fixture::REFUND_TABLE}.refunded_at") && refund_sig.include?("date"),
               "互换后退款第二列必须追溯到退款发生日列 refunded_at 的 date() 表达式，实际 #{refund_sig}")
        baseline_refund_sig = signatures(arm_leaves(fb_a, 1)).first.to_s
        expect(baseline_refund_sig.include?("posted_at"),
               "基线退款第二列应追溯到入账时间列 posted_at，实际 #{baseline_refund_sig}")
        expect(fs_a["output"] == "settle_day" && fb_a["output"] == "settle_day",
               "外层显示名保持相同")
      end

      post_map = raw_day_map(Fixture::REFUND_TABLE, "posted_at")
      occ_map = raw_day_map(Fixture::REFUND_TABLE, "refunded_at")
      ship_map = raw_day_map(Fixture::SHIP_TABLE, "shipped_at")

      record("21_swap_A_groups_match_raw_occurrence_oracle", "互换 A：出组改为发货日 + 退款发生日（真实 SQLite 读回）") do
        actual = group_pairs(rows_swap_a, "settle_day")
        predicted = [[ship_map[Fixture::BATCH_A], 1], [occ_map[Fixture::BATCH_A], 1]].sort
        expect(actual == predicted, "实际 #{actual.inspect}，发生日预言 #{predicted.inspect}")
      end

      record("22_swap_B_groups_match_raw_occurrence_oracle", "互换 B：出组改为发货日 + 退款发生日（交叉另一侧）") do
        actual = group_pairs(rows_swap_b, "settle_day")
        predicted = [[ship_map[Fixture::BATCH_B], 1], [occ_map[Fixture::BATCH_B], 1]].sort
        expect(actual == predicted, "实际 #{actual.inspect}，发生日预言 #{predicted.inspect}")
      end

      record("23_baseline_B_groups_match_raw_posting_oracle", "基线 B：出组为发货日 + 退款入账日") do
        actual = group_pairs(rows_base_b, "settle_day")
        predicted = [[ship_map[Fixture::BATCH_B], 1], [post_map[Fixture::BATCH_B], 1]].sort
        expect(actual == predicted, "实际 #{actual.inspect}，入账日预言 #{predicted.inspect}")
      end

      record("24_swap_vs_baseline_groups_observably_flip", "交叉数据使互换前后出组确实不同，且翻转的正是退款日期") do
        base_a_pairs = group_pairs(rows_base_a, "settle_day")
        swap_a_pairs = group_pairs(rows_swap_a, "settle_day")
        base_b_pairs = group_pairs(rows_base_b, "settle_day")
        swap_b_pairs = group_pairs(rows_swap_b, "settle_day")
        expect(base_a_pairs != swap_a_pairs, "A 参数下互换必须改变出组")
        expect(base_b_pairs != swap_b_pairs, "B 参数下互换必须改变出组")
        expect(base_a_pairs.map(&:first).sort == [ship_map[Fixture::BATCH_A], post_map[Fixture::BATCH_A]].sort,
               "基线 A 组日应含入账日 #{post_map[Fixture::BATCH_A]}")
        expect(swap_a_pairs.map(&:first).sort == [ship_map[Fixture::BATCH_A], occ_map[Fixture::BATCH_A]].sort,
               "互换 A 组日应含发生日 #{occ_map[Fixture::BATCH_A]}")
      end

      record("25_swap_outer_matches_arm_decomposition", "互换变体外层分组与两分支独立读回分解一致（A/B）") do
        expect(group_pairs(rows_swap_a, "settle_day") == arm_decomposition_pairs(swap_a), "A 分支分解不一致")
        expect(group_pairs(rows_swap_b, "settle_day") == arm_decomposition_pairs(swap_b), "B 分支分解不一致")
      end
    end

    def check_view_variant
      view_a = SettlementQuery.new(@sequel_db, refund_source: :view,
                                   refund_order: :occurrence_second,
                                   outer_alias: "settle_day", batch_param: Fixture::BATCH_A)
      view_b = SettlementQuery.new(@sequel_db, refund_source: :view,
                                   refund_order: :occurrence_second,
                                   outer_alias: "settle_day", batch_param: Fixture::BATCH_B)
      swap_a = SettlementQuery.new(@sequel_db, refund_order: :occurrence_second, batch_param: Fixture::BATCH_A)
      swap_b = SettlementQuery.new(@sequel_db, refund_order: :occurrence_second, batch_param: Fixture::BATCH_B)

      _da, rows_view_a, tr_view_a = run_and_trace(view_a, "部署视图变体 A（退款支=公开投影，发生日在 pos2）")
      _db, rows_view_b, tr_view_b = run_and_trace(view_b, "部署视图变体 B")
      _sa, rows_swap_a, _ = run_and_trace(swap_a, "表互换对照 A（同一语义，基表精确列）")
      _sb, rows_swap_b, _ = run_and_trace(swap_b, "表互换对照 B")

      fv_a = focus_output(tr_view_a, "settle_day")
      ship_leaves = arm_leaves(fv_a, 0)
      view_refund_leaves = arm_leaves(fv_a, 1)
      fv_b = focus_output(tr_view_b, "settle_day")
      view_refund_leaves_b = arm_leaves(fv_b, 1)

      record("30_view_A_groups_equal_swapped_table", "视图 A 真实读回出组与互换基表变体完全一致") do
        actual = group_pairs(rows_view_a, "settle_day")
        expected = group_pairs(rows_swap_a, "settle_day")
        expect(actual == expected, "视图出组 #{actual.inspect} != 基表互换 #{expected.inspect}")
      end

      record("31_view_B_groups_equal_swapped_table", "视图 B 真实读回出组与互换基表变体完全一致") do
        actual = group_pairs(rows_view_b, "settle_day")
        expected = group_pairs(rows_swap_b, "settle_day")
        expect(actual == expected, "视图出组 #{actual.inspect} != 基表互换 #{expected.inspect}")
      end

      record("32_view_lineage_shipping_exact_refund_public_only",
             "发货支仍精确到原表列；退款支只报告到视图公开列并标记证据缺口") do
        expect(ship_leaves.length == 1, "发货臂应有一个来源叶")
        ship = ship_leaves.first
        expect(ship["resolution"] == "exact_base_column" &&
               ship["relation"] == Fixture::SHIP_TABLE &&
               ship["column"] == "shipped_at" &&
               ship["transforms"] == ["date"],
               "发货来源应为 #{Fixture::SHIP_TABLE}.shipped_at[date]，实际 #{ship.inspect}")
        expect(ship["evidence"].any? { |e| e.include?("PRAGMA table_info") }, "发货来源应附目录定位证据")

        expect(view_refund_leaves.length == 1, "视图退款臂 pos2 应只有一个公开列来源叶")
        vleaf = view_refund_leaves.first
        expect(vleaf["relation"] == Fixture::REFUND_VIEW &&
               vleaf["relation_kind"] == "view" &&
               vleaf["column"] == "refund_day",
               "退款来源只能是视图公开列 #{Fixture::REFUND_VIEW}.refund_day，实际 #{vleaf.inspect}")
        expect(vleaf["resolution"] == "view_public_column_unresolved",
               "无视图定义证据时应标记 view_public_column_unresolved，实际 #{vleaf["resolution"]}")
        expect(!vleaf["gap"].nil? && vleaf["gap"].include?(Fixture::REFUND_VIEW) &&
               vleaf["gap"].include?("视图定义"),
               "必须说明缺少什么证据（视图定义/列映射），实际 gap=#{vleaf["gap"].inspect}")
        expect(vleaf["located_in_catalog"] == true, "公开列应能在 PRAGMA table_info(view) 中定位")

        all_refund_text = JSON.generate(fv_a["sources"])
        expect(!all_refund_text.include?(Fixture::REFUND_TABLE),
               "字典来源报告的退款支不得越级引用基表 #{Fixture::REFUND_TABLE}（证据边界）")
        expect(signatures(view_refund_leaves_b).first.to_s.include?("#{Fixture::REFUND_VIEW}.refund_day"),
               "B 参数下视图退款来源同样停在公开列")
      end

      record("33_view_public_projection_is_the_locatable_evidence", "复查时 PRAGMA 能定位视图公开列，且 tracer 所用列在其中") do
        view_cols = @catalog.columns_of(Fixture::REFUND_VIEW)
        used = view_refund_leaves.map { |l| l["column"] }
        expect(used.all? { |col| view_cols.include?(col) },
               "tracer 使用的公开列 #{used.inspect} 必须都在视图公开投影 #{view_cols.inspect} 中")
        expect(view_cols == %w[batch_no posted_day refund_day], "视图公开投影列集合固定")
      end

      record("34_view_data_mapping_control_readback",
             "复查控制：直接 JOIN 视图与基表，证实公开列对应两个退款日期（但字典报告不使用该证据）") do
        diag_sql = <<~SQL
          SELECT v.batch_no, v.posted_day AS view_posted_day, v.refund_day AS view_refund_day,
                 date(e.posted_at)   AS base_posted_day,
                 date(e.refunded_at) AS base_refund_day
          FROM #{Fixture::REFUND_VIEW} v
          JOIN #{Fixture::REFUND_TABLE} e ON e.batch_no = v.batch_no
          ORDER BY v.batch_no
        SQL
        diag = @gw.query(diag_sql)
        @report.observe("视图→基表 数据映射控制读回（harness 复查，不属于字典证据包）",
                       "#{diag_sql}\n#{JSON.pretty_generate(diag)}")
        expect(diag.length == 2, "视图 JOIN 基表应返回两行")
        diag.each do |row|
          expect(row["view_posted_day"] == row["base_posted_day"],
                 "#{row["batch_no"]}: posted_day 公开列应等于 date(posted_at)")
          expect(row["view_refund_day"] == row["base_refund_day"],
                 "#{row["batch_no"]}: refund_day 公开列应等于 date(refunded_at)")
        end
        # The dictionary tracer report for the same query must still be bounded.
        vleaf = arm_leaves(fv_a, 1).first
        expect(vleaf["resolution"] == "view_public_column_unresolved",
               "即使 harness 能查到映射，字典来源报告仍应只报告公开列+缺口")
      end
    end

    def check_filter_parameters
      q_a = SettlementQuery.new(@sequel_db, refund_order: :posting_second, batch_param: Fixture::BATCH_A)
      q_b = SettlementQuery.new(@sequel_db, refund_order: :posting_second, batch_param: Fixture::BATCH_B)
      q_none = SettlementQuery.new(@sequel_db, refund_order: :posting_second, batch_param: Fixture::BATCH_NONE)

      _da, rows_a, tr_a = run_and_trace(q_a, "过滤参数 A")
      _db, rows_b, tr_b = run_and_trace(q_b, "过滤参数 B")
      _dn, rows_none, tr_none = run_and_trace(q_none, "过滤参数（无匹配批次）")

      record("40_filter_A_admits_exactly_seed_rows", "过滤参数 A 只让 A 批次的原行进组（两表各一行）") do
        ship_ids = raw_filtered_ids(Fixture::SHIP_TABLE, "shipment_id", Fixture::BATCH_A)
        refund_ids = raw_filtered_ids(Fixture::REFUND_TABLE, "refund_id", Fixture::BATCH_A)
        expect(ship_ids == ["SHP-0001"], "发货表 A 批次行应为 SHP-0001，实际 #{ship_ids.inspect}")
        expect(refund_ids == ["RFD-0001"], "退款表 A 批次行应为 RFD-0001，实际 #{refund_ids.inspect}")
        expect(group_pairs(rows_a, "settle_day").length == 2, "A 参数外层应出两个日组")
      end

      record("41_filter_B_admits_exactly_seed_rows", "过滤参数 B 只让 B 批次的原行进组（两表各一行）") do
        ship_ids = raw_filtered_ids(Fixture::SHIP_TABLE, "shipment_id", Fixture::BATCH_B)
        refund_ids = raw_filtered_ids(Fixture::REFUND_TABLE, "refund_id", Fixture::BATCH_B)
        expect(ship_ids == ["SHP-0002"], "发货表 B 批次行应为 SHP-0002，实际 #{ship_ids.inspect}")
        expect(refund_ids == ["RFD-0002"], "退款表 B 批次行应为 RFD-0002，实际 #{refund_ids.inspect}")
        expect(group_pairs(rows_b, "settle_day").length == 2, "B 参数外层应出两个日组")
      end

      record("42_filter_unknown_parameter_returns_no_groups", "过滤参数换成不存在的批次时真实出组为空") do
        expect(rows_none == [], "无匹配批次应返回空结果，实际 #{rows_none.inspect}")
        expect(tr_none["filters"].length == 1, "仍应保留一个批次过滤条件的来源记录")
      end

      record("43_filter_column_kept_separate_from_group_column",
             "过滤列（批次字段）与决定组值的第二列（取日）来源分开且不同") do
        filter = tr_a["filters"].first
        expect(filter["path"] == "settled.batch_no", "外层过滤路径应为 settled.batch_no，实际 #{filter["path"]}")
        filter_sigs = signatures(filter["sources"])
        expect(filter_sigs.sort ==
               ["#{Fixture::REFUND_TABLE}.batch_no", "#{Fixture::SHIP_TABLE}.batch_no"].sort,
               "过滤列经 UNION 位置一解析到两表 batch_no: #{filter_sigs.inspect}")

        group_sigs = signatures(tr_a["group_by"].first["sources"])
        focus_sigs = signatures(focus_output(tr_a, "settle_day")["sources"])
        expect(group_sigs == focus_sigs, "GROUP BY 的列应与被换名的第二列同源: #{group_sigs.inspect} vs #{focus_sigs.inspect}")
        filter_columns = filter["sources"].map { |l| [l["relation"], l["column"]] }
        group_columns = tr_a["group_by"].first["sources"].map { |l| [l["relation"], l["column"]] }
        expect((filter_columns & group_columns).empty?,
               "过滤列与分组列不得是同一原列: filter=#{filter_columns.inspect} group=#{group_columns.inspect}")
        expect(filter["parameter"] == Fixture::BATCH_A, "应记录实际过滤参数值")
      end

      record("44_changing_filter_parameter_changes_grouped_original_rows",
             "改变过滤参数会改变真正进组的原行与出组日期，而查询结构/来源槽位不变") do
        pairs_a = group_pairs(rows_a, "settle_day")
        pairs_b = group_pairs(rows_b, "settle_day")
        expect(pairs_a != pairs_b, "A/B 出组必须不同")
        post_map = raw_day_map(Fixture::REFUND_TABLE, "posted_at")
        ship_map = raw_day_map(Fixture::SHIP_TABLE, "shipped_at")
        expect(pairs_a.map(&:first).sort == [ship_map[Fixture::BATCH_A], post_map[Fixture::BATCH_A]].sort,
               "A 组日对应 A 批次原行")
        expect(pairs_b.map(&:first).sort == [ship_map[Fixture::BATCH_B], post_map[Fixture::BATCH_B]].sort,
               "B 组日对应 B 批次原行")
        sig_a = signatures(focus_output(tr_a, "settle_day")["sources"])
        sig_b = signatures(focus_output(tr_b, "settle_day")["sources"])
        expect(sig_a == sig_b, "仅改过滤参数不应改变列来源: #{sig_a.inspect} vs #{sig_b.inspect}")
      end
    end

    def check_default_wrapped_nesting
      q = SettlementQuery.new(@sequel_db, refund_order: :posting_second, batch_param: Fixture::BATCH_A)
      dataset = q.build_default_wrapped
      sql = dataset.sql
      rows = @gw.query(sql)
      traced = @tracer.trace(dataset)
      @report.observe("Sequel 默认 union 自动包裹 + 外层 from_self（嵌套透传对照）",
                      "#{sql}\n#{JSON.pretty_generate(rows)}\n#{JSON.pretty_generate(traced)}")
      focus = focus_output(traced, "settle_day")
      record("45_tracer_peels_default_union_wrapping",
             "Sequel 默认 UNION 自动包裹的额外子查询层不影响来源解析与出组") do
        expect(rows.length == 2, "默认包裹查询应正常出两个组，实际 #{rows.length} 行")
        sig = signatures(focus["sources"])
        expected = ["#{Fixture::SHIP_TABLE}.shipped_at[date]",
                    "#{Fixture::REFUND_TABLE}.posted_at[date]"].sort
        expect(sig.sort == expected, "嵌套剥离后来源应为 #{expected.inspect}，实际 #{sig.inspect}")
        pairs = group_pairs(rows, "settle_day")
        base = SettlementQuery.new(@sequel_db, batch_param: Fixture::BATCH_A)
        base_rows = @gw.query(base.build.sql)
        expect(pairs == group_pairs(base_rows, "settle_day"), "默认包裹与显式单层 from_self 出组一致")
      end
    end
  end
end
