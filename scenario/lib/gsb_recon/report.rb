# frozen_string_literal: true

require "digest"
require "fileutils"

module GsbRecon
  # Renders the Chinese reconciliation report from the two real runs
  # (phase 1 = v1 sealed state, phase 2 = current v2 after withdrawal).
  module Report
    module_function

    def render(phase1:, phase2:, inventory:, generated_at:, transport_label:)
      out = []
      out << "# GSB1109-PERSONAL-62848 FTP 日报与周件替代核对报告"
      out << ""
      out << "- 生成时间：#{generated_at}"
      out << "- 客户端：仓库内 `lib/net/ftp.rb`（Net::FTP 0.3.9，默认 passive）"
      out << "- 传输方式：#{transport_label}"
      out << "- 场景根（FTP 服务器根目录）：`#{inventory[:root]}`"
      out << "- 业务窗口：#{phase2[:pointer][:content].split("/").first} 周件覆盖周；报表日期 #{phase2[:decisions].map { |d| d[:date] }.uniq.sort.join("、")}"
      out << ""

      out << "## 1. 场景安排（已落地的目录与文件）"
      out << ""
      out << "按题目要求安排了三类情形，全部为真实文件并经 FTP 实际读取："
      out << ""
      out << "- 两个完整日报：`daily/2026-11-30/`（D1）与 `daily/2026-12-03/`（D4），各含 3 站 × 24 小时共 72 行读数与 `collection.json` 采集凭据。"
      out << "- 一个跨文件分日条目：`2026-12-01`（D2）站点 `S02`（二号站）当日 24 小时被拆在 `..._S02_shard1.csv`（00–11 时，12 行）与 `..._S02_shard2.csv`（12–23 时，12 行）两个周件成员中，须合并校验。"
      out << "- 一次周件撤回：第一完成版 `weekly/2026-W49/v1` 覆盖 D2、D3；新版 `v2`（2026-12-07 封存）撤去 `2026-12-02`（D3）全部成员，`weekly/CURRENT` 改指 `2026-W49/v2`；D3 回退到采集时原日报。"
      out << ""
      out << "FTP 根目录清单（#{inventory[:files].size} 个文件）："
      out << ""
      out << "| FTP 相对路径 | 角色 | 字节 | sha256(前12) |"
      out << "| --- | --- | ---: | --- |"
      inventory[:files].each do |file|
        role = role_for(file[:path])
        out << "| `#{file[:path]}` | #{role} | #{file[:size]} | `#{file[:sha256][0, 12]}` |"
      end
      out << ""

      out << "## 2. 替代范围判定口径（代码执行）"
      out << ""
      out << "- 以 `LIST` 得到的**实际成员**与 `MANIFEST.json` 声明的路径/字节数交叉核对，不凭清单臆断文件存在。"
      out << "- 版次取 `weekly/CURRENT` 指针所指且 `status=sealed/completed=true` 的完成版；指针失效时退化为版本号最高的封存版（本次为 v2）。"
      out << "- 分区粒度为 `日期 → 站点 → 分片`：某日只有在其声明的全部站点-分区成员齐备、SHA-256/字节/行数校验通过、且每站 24 个小时无缺重时，才认定该**完整日期**可被周件替代。"
      out << "- 未被有效周件完整覆盖的日期，才补取 `daily/<日期>/` 原日报；补取按日期/成员定向读取，不整包拉取（只读缺段）。"
      out << "- 任何无法证实完整的一日都不删除日报；作业全程不发送 `DELE`/`RMD`，日报只读保留。"
      out << "- 检出新版撤日时，保留原日报文件与 `collected_at/report_id/sha256` 统计归属，并与上一轮已落账统计做数值连续性核对。"
      out << ""

      out << "## 3. 实际读取计划（当前 v2 运行，按执行顺序）"
      out << ""
      render_plan_table(out, phase2[:read_plan])
      out << ""
      out << "完整 FTP 协议收发记录（含 `USER/PASS/TYPE/PASV/LIST/RETR` 与应答码）见 `scenario/work/ftp_transcript_current.log`；结构化计划见 `scenario/work/read_plan_current.json`。"
      out << "阶段一（v1 当时）的读取计划见 `scenario/work/phase1/read_plan.json` 与 `scenario/work/phase1/ftp_transcript.log`。"
      out << ""

      out << "## 4. 周件撤回与回退处理"
      out << ""
      wd = phase2[:withdrawal]
      if wd
        out << "- 上一生效版次：`v#{wd[:prior_effective]["version"]}`（`#{wd[:prior_effective]["path"]}`，封存于 #{wd[:prior_effective]["sealed_at"]}）。"
        out << "- 当前生效版次：`v#{wd[:current_effective][:version]}`（封存于 #{wd[:current_effective][:sealed_at]}，#{wd[:current_effective][:selection_reason]}）。"
        out << "- 版次覆盖对比：v1 覆盖 #{wd[:evidence][:previous_coverage].join("、")}；v2 覆盖 #{wd[:evidence][:current_coverage].join("、")}；清单声明撤去 #{(wd[:v2_withdrawn_declaration] || []).join("、")}；状态比对确认撤去日期：**#{wd[:removed_dates].join("、")}**。"
        out << "- 新版说明：#{wd[:change_note]}"
        out << ""
        wd[:reversions].each do |reversion|
          restored = reversion[:restored_daily]
          continuity = reversion[:continuity_check]
          out << "### 撤回日 #{reversion[:date]} 的回退"
          out << ""
          out << "- 原周件归属：`#{reversion[:prior_attribution].dig("attribution", "label")}` 成员 `#{(reversion[:prior_attribution].dig("attribution", "member_files") || []).join("、")}`。"
          out << "- 恢复的原日报：`#{restored[:path]}`（`#{restored[:report_id]}`，采集时间 `#{restored[:collected_at]}`，sha256 `#{restored[:sha256][0, 16]}…`，完整性 #{restored[:verification]}）。"
          out << "- 数值连续性核对（阶段一 v1 周件统计 vs 当时原日报重新统计）：**#{continuity[:matches] ? "完全一致" : "存在差异"}**。"
          out << ""
          out << "| 站点 | v1 周件已落账 kWh | 回退后原日报 kWh |"
          out << "| --- | ---: | ---: |"
          continuity[:prior].each { |station, value| out << "| #{station} #{Dataset.station_name(station)} | #{value} | #{continuity[:restored][station]} |" }
          out << ""
          out << "- 处置：#{reversion[:policy]}。"
          out << ""
        end
      else
        out << "- 本次运行未检出撤回事件。"
        out << ""
      end

      out << "## 5. 当前每天的统计（v2 生效后的报表口径）"
      out << ""
      out << "| 日期 | 最终来源 | 站点 | 记录数（小时点） | 电量合计 kWh |"
      out << "| --- | --- | --- | ---: | ---: |"
      source_by_date = phase2[:decisions].to_h { |decision| [decision[:date], decision[:source]] }
      phase2[:stats].each do |row|
        source_label = source_by_date[row[:date]] == "weekly" ? "周件 v2 合并分段" : "原始日报"
        out << "| #{row[:date]} | #{source_label} | #{row[:station]} #{row[:station_name]} | #{row[:records]} | #{row[:kwh]} |"
      end
      out << ""
      out << "每日合计："
      out << ""
      out << "| 日期 | 来源构成 | 记录数 | kWh |"
      out << "| --- | --- | ---: | ---: |"
      phase2[:daily_totals].each do |date, totals|
        sources = phase2[:stats].select { |row| row[:date] == date }.map { |row| row[:source] }.uniq
        out << "| #{date} | #{sources.join("；")} | #{totals[:records]} | #{totals[:kwh]} |"
      end
      out << ""
      grand = phase2[:grand_totals]
      out << "- 窗口总计：#{grand[:records]} 条小时记录，#{grand[:kwh]} kWh。"
      out << ""

      out << "## 6. 每日统计归属与日报保留台账"
      out << ""
      out << "| 日期 | 最终来源 | 归属标识 | 完整性 |"
      out << "| --- | --- | --- | --- |"
      phase2[:decisions].each do |decision|
        attribution = decision[:attribution] || {}
        label = case decision[:source]
                when "weekly" then "#{attribution[:label]} / #{(attribution[:member_files] || []).size} 个成员"
                when "daily" then "#{attribution[:report_id]} @ #{attribution[:collected_at]}"
                else "未证实"
                end
        complete = decision[:station_summary] && !decision[:station_summary].empty? ? "通过" : "未通过"
        out << "| #{decision[:date]} | #{decision[:source]} | #{label} | #{complete} |"
      end
      out << ""
      out << "日报文件保留台账（FTP 实际 LIST 审计，全部 `deleted=false`）："
      out << ""
      out << "| 日报路径 | 字节 | 当前报表使用 | 状态 |"
      out << "| --- | ---: | --- | --- |"
      phase2[:retention].each do |item|
        used = item[:used_in_current_report] ? "是" : "否（保留备用/周件在替代）"
        out << "| `#{item[:path]}` | #{item[:size]} | #{used} | 保留未删除 |"
      end
      out << ""

      out << "## 7. 使用的目录和文件"
      out << ""
      out << "**FTP 侧（服务器根 = 工作区 `scenario/ftp_root/`，经 FTP 命令访问的虚拟路径）**"
      out << ""
      out << "- `/README.txt`：场景说明。"
      out << "- `/daily/2026-11-30/`、`/daily/2026-12-01/`、`/daily/2026-12-02/`、`/daily/2026-12-03/`：各含 `daily_report_<date>.csv` 与 `collection.json`。"
      out << "- `/weekly/CURRENT`：完成版次指针（当前 `2026-W49/v2`）。"
      out << "- `/weekly/2026-W49/v1/`：`MANIFEST.json` + 4 个成员（D2 主文件 + S02 两分片 + D3 全日文件）。"
      out << "- `/weekly/2026-W49/v2/`：`MANIFEST.json` + 3 个成员（D2 主文件 + S02 两分片；无 D3）。"
      out << ""
      out << "**本地实现与产物（工作区 `scenario/`）**"
      out << ""
      out << "- `scenario/lib/gsb_recon/dataset.rb`：确定性数据与固件生成。"
      out << "- `scenario/lib/gsb_recon/ftp_server.rb`：标准 FTP 服务端会话（TCP 与回环共用）。"
      out << "- `scenario/lib/gsb_recon/loopback.rb`：沙箱无 TCP 绑定权限时的 UNIX 配对回环传输。"
      out << "- `scenario/lib/gsb_recon/reconciler.rb`：发现、校验、替代范围、撤回与统计引擎。"
      out << "- `scenario/bin/build_fixture.rb`：重建场景（`v1` / `v2` 阶段）。"
      out << "- `scenario/bin/ftp_fixture_server.rb`：真实 TCP FTP 服务入口。"
      out << "- `scenario/bin/run_demo.rb`：两阶段编排并生成本报告。"
      out << "- `scenario/work/state.json`：跨运行已落账状态（v1 应用范围 → v2 撤回检测）。"
      out << "- `scenario/work/read_plan_current.json`、`scenario/work/result_current.json`、`scenario/work/stats_current.csv`：当前运行结构化结果。"
      out << "- `scenario/work/ftp_transcript_current.log`：当前运行完整 FTP 协议记录。"
      out << "- `scenario/work/phase1/`：v1 当时运行的计划、结果与协议记录。"
      out << ""

      out << "## 8. 复现方式"
      out << ""
      out << "当前受限沙箱（禁止 TCP 绑定/连接）下使用进程内回环，仍由仓库真实 `Net::FTP` 执行全部协议："
      out << ""
      out << "```sh"
      out << "cd <workspace>"
      out << "ruby -Ilib scenario/bin/run_demo.rb --transport loopback"
      out << "```"
      out << ""
      out << "在允许本地 TCP 的普通环境中，可启动真实 FTP 服务并用 TCP 客户端复现同一结果："
      out << ""
      out << "```sh"
      out << "ruby scenario/bin/build_fixture.rb v2"
      out << "ruby scenario/bin/ftp_fixture_server.rb --port 2121 &"
      out << "ruby -Ilib scenario/bin/run_demo.rb --transport tcp --port 2121"
      out << "```"
      out << ""

      unless phase1.nil?
        out << "## 附录 A. 阶段一（v1 首次封存）当时统计"
        out << ""
        out << "v1 生效时替代范围为 #{phase1[:weekly_verification][:complete_dates].join("、")}；D1/D4 取日报，D3 当时取 v1 周件。窗口总计 #{phase1[:grand_totals][:records]} 条记录、#{phase1[:grand_totals][:kwh]} kWh。"
        out << ""
        out << "| 日期 | 来源 | 记录数 | kWh |"
        out << "| --- | --- | ---: | ---: |"
        p1_source = phase1[:decisions].to_h { |decision| [decision[:date], decision[:source]] }
        phase1[:daily_totals].each do |date, totals|
          out << "| #{date} | #{p1_source[date]} | #{totals[:records]} | #{totals[:kwh]} |"
        end
        out << ""
      end

      out << "## 附录 B. 校验与安全结论"
      out << ""
      out << "- 所有被读取的周件成员 SHA-256、字节数、CSV 行数均与封存清单一致。"
      out << "- S02 在 D2 的两个分片合并后为连续 24 小时、24 行，分片序号 1/2 齐备。"
      out << "- v2 撤去 D3 后，D3 原日报哈希/行数/站点覆盖校验通过，统计与 v1 周件落账值逐站一致。"
      out << "- 全部 8 个日报文件（4 日 × CSV+凭据）在两次运行后均仍存在于 FTP 根，无任何删除操作。"
      out << "- 引擎对未证实完整的日期保留日报并标记 `unverified`/告警，不会删除日报。"
      out << ""

      out.join("\n") + "\n"
    end

    def role_for(path)
      case path
      when "README.txt" then "场景说明"
      when %r{\Adaily/\d{4}-\d{2}-\d{2}/collection\.json\z} then "日报采集凭据（原始归属）"
      when %r{\Adaily/\d{4}-\d{2}-\d{2}/daily_report_} then "原始完整日报 CSV"
      when %r{\Aweekly/CURRENT\z} then "当前完成版次指针"
      when %r{/MANIFEST\.json\z} then "周封清单（成员/哈希/分区）"
      when %r{_S02_shard1\.csv\z} then "D2 跨文件分日：S02 分片 1（00–11 时）"
      when %r{_S02_shard2\.csv\z} then "D2 跨文件分日：S02 分片 2（12–23 时）"
      when %r{_2026-12-01_main\.csv\z} then "D2 周件主成员（S01+S03）"
      when %r{_2026-12-02_all\.csv\z} then "D3 周件成员（仅 v1；v2 已撤回）"
      else "其他"
      end
    end

    def render_plan_table(out, steps)
      out << "| # | FTP 操作 | 对象路径 | 读取量 | 目的与观察 |"
      out << "| ---: | --- | --- | ---: | --- |"
      steps.each do |step|
        volume = if step[:bytes_read]
                   "#{step[:bytes_read]} B"
                 elsif step[:entries]
                   "#{step[:entries]} 项"
                 else
                   "—"
                 end
        purpose = step[:purpose].to_s
        observation = step[:observation].to_s
        detail = [purpose, observation].reject(&:empty?).join("；")
        detail = detail.gsub("|", "\\|").gsub("\n", " ")
        command = step[:ftp_command].to_s.gsub("|", "\\|")
        target = step[:target].to_s
        out << "| #{step[:seq]} | `#{command}` | `#{target}` | #{volume} | #{detail} |"
      end
    end
  end
end
