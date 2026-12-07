# frozen_string_literal: true

require "csv"
require "json"
require "digest"
require "date"
require "fileutils"

module GsbRecon
  # Reconciles FTP daily reports against versioned weekly sealed lists.
  #
  # Replacement scope is decided from three facts only:
  #   1. actual members returned by FTP LIST (not just what a manifest claims);
  #   2. the completed sealed version selected via the CURRENT pointer / highest
  #      sealed version;
  #   3. partition granularity (date -> station -> shard).
  #
  # A date is replaced by a weekly package only when every station-day
  # partition is present, hash/row verified and its hour coverage is complete.
  # Everything else is supplemented from the original daily report, reading
  # only the required missing segments. Daily files are never deleted or
  # overwritten; a weekly withdrawal reverts the day to the preserved daily
  # report and keeps its original collection attribution.
  class Reconciler
    LIST_ENTRY = /\A([d-])[rwxstST-]{9}\s+\d+\s+\S+\s+\S+\s+(\d+)\s+([A-Z][a-z]{2})\s+(\d{1,2})\s+(\d{2}:\d{2}|\d{4})\s+(.+?)\z/

    def initialize(ftp, phase:, state_path:, plan_path:, result_path:, transport:)
      @ftp = ftp
      @phase = phase
      @state_path = state_path
      @plan_path = plan_path
      @result_path = result_path
      @transport = transport
      @plan = []
      @seq = 0
      @warnings = []
      @events = []
    end

    def run
      started_at = Time.now
      root_listing = ftp_list("/", "发现 FTP 根目录的日报区、周件区与说明文件")
      pwd_response = @ftp.sendcmd("PWD")
      record_step(stage: "session", ftp_command: "PWD", target: "/", purpose: "确认 FTP 会话当前目录", observation: pwd_response.strip)

      weekly_root_entries = ftp_list("/weekly", "发现周件区的周目录与 CURRENT 完成版次指针")
      pointer_raw = ftp_read("/weekly/CURRENT", "读取当前生效完成版次指针，确定本次生效版次")
      pointer = pointer_raw.strip
      @plan.last[:observation] = "CURRENT -> #{pointer}"

      week = pointer.split("/").first
      week_dir = "/weekly/#{week}"
      version_entries = ftp_list(week_dir, "列出实际存在的周件版次目录（v1 封存版与 v2 新版）")

      versions = discover_versions(week_dir, version_entries)
      effective = select_effective_version(versions, pointer)

      weekly = verify_weekly(effective)

      # Retention audit at metadata granularity: LIST every daily partition
      # directory, but do not fetch daily content until a date actually needs
      # the daily source (minimal / missing-segment-only reads).
      daily_root_entries = ftp_list("/daily", "列出全部日报日期分区（保留清单审计）")
      daily_date_dirs = daily_root_entries.select { |entry| entry[:type] == "dir" }.map { |entry| entry[:name] }.sort
      daily_index = {}
      daily_date_dirs.each do |date|
        daily_index[date] = ftp_list("/daily/#{date}", "LIST 审计日报 #{date} 的原始文件保留情况（仅目录元数据）")
      end

      prior_state = load_state
      withdrawal = detect_withdrawal(prior_state, effective, weekly, versions)

      window_dates = (daily_date_dirs + weekly[:complete_dates] +
                      versions.flat_map { |version| version[:manifest]["coverage"].map { |cov| cov["date"] } }).uniq.sort
      daily_needed_dates = window_dates.reject { |date| weekly[:complete_dates].include?(date) }
      daily = {}
      daily_needed_dates.each do |date|
        daily[date] = audit_daily(date, daily_index[date])
      end

      decisions = []
      stats_rows = []
      daily_sourced_dates = []
      window_dates.each do |date|
        if weekly[:complete_dates].include?(date)
          source_rows = weekly[:datasets][date].values.flatten
          attribution = weekly_attribution(effective, weekly, date)
          decisions << decision(date, "weekly", "effective weekly version covers every complete station-day partition", attribution, weekly[:station_days][date])
          stats_rows.concat(aggregate_rows(date, source_rows, "weekly:#{effective[:label]}"))
        else
          verified = daily[date]
          unless verified && verified[:complete]
            @warnings << "日期 #{date} 的日报无法证实完整，保留日报且不得删除；该日标记为未证实"
            decisions << decision(date, "unverified", "weekly 未覆盖且日报完整性未通过", { "daily_path" => "/daily/#{date}" }, nil)
            next
          end
          daily_sourced_dates << date
          attribution = daily_attribution(verified)
          if withdrawal && withdrawal[:removed_dates].include?(date)
            apply_withdrawal_revert(withdrawal, date, verified, prior_state)
          end
          decisions << decision(date, "daily", "周件替代范围之外（或新版撤回），补取该日原日报缺段", attribution, verified[:station_summary])
          stats_rows.concat(aggregate_rows(date, verified[:rows], "daily:#{date}"))
        end
      end

      retention = build_retention_ledger(daily_index, daily, daily_sourced_dates)
      state = build_state(effective, decisions, stats_rows, withdrawal)
      write_json(@state_path, state)

      result = {
        phase: @phase,
        transport: @transport,
        ran_at: started_at.iso8601,
        finished_at: Time.now.iso8601,
        pwd_response: pwd_response.strip,
        root_entries: root_listing.map { |entry| entry[:name] },
        pointer: { path: "/weekly/CURRENT", content: pointer },
        week: week,
        versions: versions.map { |version| version[:public] },
        effective_version: effective[:public],
        weekly_verification: weekly[:public],
        daily_verification: daily.map { |date, info| [date, info[:public]] }.to_h,
        withdrawal: withdrawal,
        decisions: decisions,
        stats: stats_rows,
        daily_totals: daily_totals(stats_rows),
        grand_totals: grand_totals(stats_rows),
        retention: retention,
        warnings: @warnings,
        read_plan: @plan
      }
      write_json(@plan_path, { generated_at: result[:ran_at], phase: @phase, step_count: @plan.size, steps: @plan })
      write_json(@result_path, result)
      result
    end

    private

    def record_step(attributes)
      @seq += 1
      step = { seq: @seq }.merge(attributes)
      @plan << step
      step
    end

    def ftp_list(path, purpose)
      raw_lines = @ftp.list(path)
      entries = raw_lines.filter_map { |line| parse_listing_line(line) }
      record_step(stage: "list", ftp_command: "LIST #{path}", target: path,
                  entries: entries.size, purpose: purpose,
                  observation: entries.map { |entry| "#{entry[:type]}:#{entry[:name]}" }.join(", "))
      entries
    end

    def ftp_read(path, purpose)
      buffer = String.new.b
      @ftp.retrbinary("RETR #{path}", 65_536) do |chunk|
        buffer << chunk
      end
      record_step(stage: "read", ftp_command: "RETR #{path}", target: path,
                  bytes_read: buffer.bytesize, purpose: purpose)
      buffer
    end

    def parse_listing_line(line)
      match = LIST_ENTRY.match(line)
      return nil unless match
      {
        type: match[1] == "d" ? "dir" : "file",
        size: match[2].to_i,
        month: match[3],
        day: match[4].to_i,
        time_or_year: match[5],
        name: match[6]
      }
    end

    def discover_versions(week_dir, version_entries)
      version_dirs = version_entries.select { |entry| entry[:type] == "dir" && entry[:name] =~ /\Av\d+\z/ }
      version_dirs.sort_by { |entry| entry[:name].delete_prefix("v").to_i }.map do |entry|
        version_path = "#{week_dir}/#{entry[:name]}"
        members_listing = ftp_list(version_path, "核对 #{entry[:name]} 实际成员与封存清单")
        manifest_bytes = ftp_read("#{version_path}/MANIFEST.json", "读取 #{entry[:name]} 完成版次封存清单")
        manifest = JSON.parse(manifest_bytes)
        listed_files = members_listing.select { |item| item[:type] == "file" }
        listed_by_name = listed_files.to_h { |item| [item[:name], item] }
        member_checks = manifest.fetch("members").map do |member|
          actual = listed_by_name[member["path"]]
          {
            path: member["path"],
            listed: !actual.nil?,
            listed_size: actual&.fetch(:size),
            manifest_bytes: member["bytes"],
            size_match: actual && actual[:size] == member["bytes"]
          }
        end
        manifest_listed = listed_by_name.key?("MANIFEST.json")
        members_match = manifest_listed && member_checks.all? { |check| check[:listed] && check[:size_match] }
        public_view = {
          label: entry[:name],
          path: version_path,
          version: manifest["version"],
          status: manifest["status"],
          completed: manifest["completed"],
          sealed_at: manifest["sealed_at"],
          members_match: members_match,
          selected: false,
          selection_reason: nil,
          member_checks: member_checks,
          listed_members: listed_files.map { |item| { name: item[:name], size: item[:size] } },
          manifest_members: manifest.fetch("members").map { |member| { path: member["path"], bytes: member["bytes"], sha256: member["sha256"], rows: member["rows"] } },
          coverage_dates: manifest["coverage"].map { |cov| cov["date"] },
          withdrawn_dates: manifest["withdrawn_dates"] || []
        }
        {
          label: entry[:name],
          path: version_path,
          version: manifest["version"],
          status: manifest["status"],
          completed: manifest["completed"],
          sealed_at: manifest["sealed_at"],
          manifest: manifest,
          members_listing: listed_files.map { |item| { name: item[:name], size: item[:size] } },
          member_checks: member_checks,
          members_match: members_match,
          public: public_view
        }
      end
    end

    def select_effective_version(versions, pointer)
      pointer_path = "/weekly/#{pointer}"
      selected = versions.find { |version| version[:path] == pointer_path }
      reason = "CURRENT 指针指向 #{pointer}，且该版 manifest 标记 status=sealed/completed=true"
      if selected.nil? || selected[:status] != "sealed" || !selected[:completed]
        candidates = versions.select { |version| version[:status] == "sealed" && version[:completed] }
        selected = candidates.max_by { |version| version[:version] }
        reason = "CURRENT 指针无效；按实际完成版次选取版本号最高的封存版 v#{selected[:version]}"
      end
      unless selected[:members_match]
        @warnings << "生效版次 #{selected[:label]} 的实际成员与清单不一致，替代范围需保守处理"
      end
      selected[:public][:selected] = true
      selected[:public][:selection_reason] = reason
      record_step(stage: "decision", ftp_command: "select-version", target: selected[:path],
                  purpose: "依据实际成员、完成版次与指针确定替代版次", observation: reason)
      selected
    end

    def verify_weekly(effective)
      manifest = effective[:manifest]
      datasets = Hash.new { |hash, key| hash[key] = {} }
      station_days = {}
      member_reports = []

      manifest.fetch("members").each do |member|
        path = "#{effective[:path]}/#{member["path"]}"
        bytes = ftp_read(path, "读取周件成员分段以校验并重建分区：#{member["path"]}")
        sha_ok = Digest::SHA256.hexdigest(bytes) == member["sha256"]
        bytes_ok = bytes.bytesize == member["bytes"]
        table = CSV.parse(bytes, headers: true)
        rows = table.map { |row| row.to_h }
        rows_ok = rows.size == member["rows"]
        member_report = {
          path: member["path"], bytes: bytes.bytesize, manifest_bytes: member["bytes"],
          sha256: member["sha256"], sha_ok: sha_ok, bytes_ok: bytes_ok,
          rows: rows.size, manifest_rows: member["rows"], rows_ok: rows_ok,
          partitions: member["partitions"]
        }
        member_reports << member_report
        raise "周件成员校验失败: #{member["path"]}" unless sha_ok && bytes_ok && rows_ok

        member["partitions"].each do |partition|
          date = partition["date"]
          station = partition["station"]
          datasets[date][station] ||= []
          datasets[date][station].concat(rows.select { |row| row["station"] == station && row["date"] == date })
        end
      end

      complete_dates = []
      manifest["coverage"].each do |coverage|
        date = coverage["date"]
        station_days[date] = {}
        coverage["stations"].each do |station|
          rows = datasets.dig(date, station) || []
          hours = rows.map { |row| row["hour"] }.sort
          expected_hours = (0...24).map { |hour| format("%02d", hour) }
          hour_complete = hours == expected_hours
          segment_info = collect_segment_info(manifest, date, station)
          complete = rows.size == 24 && hour_complete && segment_info[:segments_present]
          station_days[date][station] = {
            complete: complete, records: rows.size,
            kwh: rows.sum { |row| row["kwh"].to_i },
            hours_complete: hour_complete,
            segments: segment_info[:segments],
            merged_from: segment_info[:member_paths]
          }
        end
        date_complete = coverage["stations"].all? { |station| station_days[date][station][:complete] }
        complete_dates << date if date_complete
      end
      complete_dates = complete_dates.uniq.sort

      public = {
        effective_label: effective[:label],
        complete_dates: complete_dates,
        member_reports: member_reports,
        station_days: station_days
      }
      { datasets: datasets, complete_dates: complete_dates, station_days: station_days, public: public }
    end

    def collect_segment_info(manifest, date, station)
      partitions = manifest["members"].flat_map { |member| member["partitions"].map { |part| [member, part] } }
      matching = partitions.select { |_member, part| part["date"] == date && part["station"] == station }
      sharded = matching.any? { |_member, part| part.key?("shard_index") }
      if sharded
        shards = matching.map { |_member, part| part }.sort_by { |part| part["shard_index"] }
        indexes = shards.map { |part| part["shard_index"] }
        counts = shards.map { |part| part["shard_count"] }.uniq
        present = counts.size == 1 && indexes.sort == (1..counts.first).to_a
        segments = shards.map do |part|
          member = matching.find { |_member, candidate| candidate == part }&.first
          { shard_index: part["shard_index"], shard_count: part["shard_count"], hours: part["hours"], rows: part["rows"], file: member&.fetch("path") }
        end
        { segments_present: present, segments: segments, member_paths: matching.map { |member, _part| member["path"] }.uniq }
      else
        {
          segments_present: matching.size == 1 && matching.first[1]["hours"] == "00-23",
          segments: matching.map { |_member, part| { hours: part["hours"], rows: part["rows"] } },
          member_paths: matching.map { |member, _part| member["path"] }.uniq
        }
      end
    end

    def audit_daily(date, entries)
      files = entries.select { |entry| entry[:type] == "file" }
      by_name = files.to_h { |entry| [entry[:name], entry] }
      marker_name = "collection.json"
      marker_entry = by_name[marker_name]
      return { complete: false, reason: "missing collection.json", files: files.map { |e| e[:name] } } unless marker_entry

      marker_bytes = ftp_read("/daily/#{date}/#{marker_name}", "读取 #{date} 原日报采集凭据 collection.json")
      marker = JSON.parse(marker_bytes)
      csv_name = marker["file"]
      csv_entry = by_name[csv_name]
      csv_bytes = ftp_read("/daily/#{date}/#{csv_name}", "补取 #{date} 未被周件覆盖的原始日报（只读该日缺段）")
      sha_ok = Digest::SHA256.hexdigest(csv_bytes) == marker["sha256"]
      bytes_ok = csv_bytes.bytesize == marker["bytes"]
      table = CSV.parse(csv_bytes, headers: true)
      rows = table.map { |row| row.to_h }
      rows_ok = rows.size == marker["expected_rows"]
      hours_by_station = rows.group_by { |row| row["station"] }.transform_values { |group| group.map { |row| row["hour"] }.sort }
      stations_complete = marker["stations"].all? do |station|
        hours_by_station[station] == (0...24).map { |hour| format("%02d", hour) }
      end
      complete = sha_ok && bytes_ok && rows_ok && stations_complete && !csv_entry.nil? && csv_entry[:size] == marker["bytes"]

      station_summary = rows.group_by { |row| row["station"] }.map do |station, group|
        { station: station, records: group.size, kwh: group.sum { |row| row["kwh"].to_i } }
      end.sort_by { |item| item[:station] }

      {
        complete: complete,
        marker: marker,
        rows: rows,
        station_summary: station_summary,
        files: files.map { |entry| { name: entry[:name], size: entry[:size] } },
        verification: { sha_ok: sha_ok, bytes_ok: bytes_ok, rows_ok: rows_ok, stations_complete: stations_complete },
        public: {
          complete: complete,
          report_id: marker["report_id"],
          collected_at: marker["collected_at"],
          path: "/daily/#{date}/#{csv_name}",
          marker_path: "/daily/#{date}/#{marker_name}",
          sha256: marker["sha256"],
          bytes: csv_bytes.bytesize,
          rows: rows.size,
          station_summary: station_summary,
          checks: { sha_ok: sha_ok, bytes_ok: bytes_ok, rows_ok: rows_ok, stations_complete: stations_complete }
        }
      }
    end

    def load_state
      return nil unless File.file?(@state_path)
      JSON.parse(File.read(@state_path))
    rescue JSON::ParserError
      nil
    end

    def detect_withdrawal(prior_state, effective, weekly, versions)
      return nil if prior_state.nil?
      prior_effective = prior_state["effective"]
      prior_applied = prior_state["applied"] || {}
      prior_weekly_dates = prior_applied.select { |_date, info| info["source"] == "weekly" }.keys
      removed_dates = prior_weekly_dates - weekly[:complete_dates]

      previous_version = versions.find { |version| version[:version] == prior_effective["version"] }
      current_manifest = effective[:manifest]
      previous_coverage = previous_version ? previous_version[:manifest]["coverage"].map { |cov| cov["date"] }.sort : prior_weekly_dates.sort
      current_coverage = current_manifest["coverage"].map { |cov| cov["date"] }.sort
      manifest_removed = previous_coverage - current_coverage

      return nil if removed_dates.empty? && manifest_removed.empty?

      event = {
        type: "weekly_withdrawal",
        detected_at: Time.now.iso8601,
        prior_effective: prior_effective,
        current_effective: effective[:public],
        removed_dates: removed_dates.sort,
        manifest_removed_dates: manifest_removed.sort,
        v2_withdrawn_declaration: current_manifest["withdrawn_dates"],
        change_note: current_manifest["change_note"],
        evidence: {
          previous_version_path: previous_version&.fetch(:path),
          previous_coverage: previous_coverage,
          current_coverage: current_coverage
        },
        reversions: []
      }
      record_step(stage: "decision", ftp_command: "diff-versions", target: effective[:path],
                  purpose: "比对上一完成版次与新版实际成员，识别被撤去日期",
                  observation: "撤去日期=#{removed_dates.sort.join(", ")}")
      event
    end

    def apply_withdrawal_revert(withdrawal, date, daily_audit, prior_state)
      prior_attribution = (prior_state["applied"] || {})[date] || {}
      continuity = compare_with_prior_stats(date, daily_audit, prior_state)
      reversion = {
        date: date,
        prior_source: prior_attribution["source"],
        prior_attribution: prior_attribution,
        restored_daily: daily_attribution(daily_audit),
        daily_complete: daily_audit[:complete],
        continuity_check: continuity,
        policy: "保留原始日报文件与其采集时统计归属；报表来源由周件 v1 回退到采集当日原日报"
      }
      withdrawal[:reversions] << reversion
      @events << { date: date, action: "revert_to_daily", continuity_matches: continuity[:matches] }
      record_step(stage: "decision", ftp_command: "withdrawal-revert", target: "/daily/#{date}",
                  purpose: "周件撤回 #{date}：验证原日报完整后回退统计归属",
                  observation: "原日报 #{daily_audit[:marker]["report_id"]} collected_at=#{daily_audit[:marker]["collected_at"]}；数值连续性=#{continuity[:matches]}" )
    end

    def compare_with_prior_stats(date, daily_audit, prior_state)
      prior_stats = prior_state.dig("applied", date, "station_stats") || []
      current_stats = daily_audit[:station_summary]
      prior_by_station = prior_stats.to_h { |item| [item["station"], item["kwh"]] }
      current_by_station = current_stats.to_h { |item| [item[:station], item[:kwh]] }
      mismatches = current_by_station.keys.select { |station| prior_by_station[station] != current_by_station[station] }
      {
        matches: mismatches.empty? && prior_by_station.size == current_by_station.size,
        prior: prior_by_station,
        restored: current_by_station,
        mismatches: mismatches
      }
    end

    def decision(date, source, reason, attribution, station_summary)
      {
        date: date,
        source: source,
        reason: reason,
        attribution: attribution,
        station_summary: station_summary || [],
        decided_at: Time.now.iso8601
      }
    end

    def weekly_attribution(effective, weekly, date)
      station_days = weekly[:station_days][date] || {}
      members = station_days.values.flat_map { |info| info[:merged_from] }.uniq
      {
        kind: "weekly-sealed",
        week: effective[:manifest]["week"],
        version: effective[:version],
        label: effective[:label],
        sealed_at: effective[:sealed_at],
        package_path: effective[:path],
        member_files: members,
        verification: "sha256/bytes/rows 全部通过，分区小时覆盖完整"
      }
    end

    def daily_attribution(audit)
      marker = audit[:marker]
      {
        kind: "daily-report",
        report_id: marker["report_id"],
        date: marker["date"],
        collected_at: marker["collected_at"],
        collector: marker["collector"],
        path: "/daily/#{marker["date"]}/#{marker["file"]}",
        marker_path: "/daily/#{marker["date"]}/collection.json",
        sha256: marker["sha256"],
        verification: "collection.json 哈希/行数/站点小时覆盖全部通过"
      }
    end

    def aggregate_rows(date, rows, source_tag)
      rows.group_by { |row| row["station"] }.map do |station, group|
        {
          date: date,
          station: station,
          station_name: Dataset.station_name(station),
          records: group.size,
          kwh: group.sum { |row| row["kwh"].to_i },
          source: source_tag
        }
      end.sort_by { |row| row[:station] }
    end

    def daily_totals(stats_rows)
      stats_rows.group_by { |row| row[:date] }.transform_values do |rows|
        { records: rows.sum { |row| row[:records] }, kwh: rows.sum { |row| row[:kwh] } }
      end.sort.to_h
    end

    def grand_totals(stats_rows)
      { records: stats_rows.sum { |row| row[:records] }, kwh: stats_rows.sum { |row| row[:kwh] } }
    end

    def build_retention_ledger(daily_index, audited, daily_sourced_dates)
      ledger = []
      daily_index.sort.each do |date, entries|
        date_used = daily_sourced_dates.include?(date)
        audit = audited[date]
        marker_file = audit&.dig(:marker, "file")
        entries.select { |entry| entry[:type] == "file" }.each do |file|
          is_report_csv = file[:name] == marker_file
          is_marker = file[:name] == "collection.json"
          used = date_used && audit && audit[:complete] && (is_report_csv || is_marker)
          ledger << {
            date: date,
            path: "/daily/#{date}/#{file[:name]}",
            size: file[:size],
            exists_on_ftp: true,
            deleted: false,
            deleted_by_job: false,
            content_verified: audit ? audit[:complete] : nil,
            used_in_current_report: used,
            retention_policy: "原始日报及采集凭据永久保留；周件替代不删除日报，撤回时直接复用"
          }
        end
      end
      ledger
    end

    def build_state(effective, decisions, stats_rows, withdrawal)
      applied = {}
      decisions.each do |decision_item|
        date = decision_item[:date]
        next if decision_item[:source] == "unverified"
        station_stats = stats_rows.select { |row| row[:date] == date }.map do |row|
          { station: row[:station], records: row[:records], kwh: row[:kwh] }
        end
        applied[date] = {
          source: decision_item[:source],
          attribution: decision_item[:attribution],
          station_stats: station_stats,
          decided_at: decision_item[:decided_at]
        }
      end
      prior_events = File.file?(@state_path) ? (JSON.parse(File.read(@state_path))["events"] rescue []) : []
      {
        updated_at: Time.now.iso8601,
        phase: @phase,
        effective: {
          week: effective[:manifest]["week"],
          version: effective[:version],
          label: effective[:label],
          pointer: "/weekly/CURRENT",
          sealed_at: effective[:sealed_at],
          path: effective[:path]
        },
        applied: applied,
        events: (prior_events || []) + @events.map { |event| event.merge(at: Time.now.iso8601) } +
                (withdrawal ? [{ type: "withdrawal_snapshot", dates: withdrawal[:removed_dates], at: Time.now.iso8601 }] : [])
      }
    end

    def write_json(path, object)
      FileUtils.mkdir_p(File.dirname(path))
      File.write(path, JSON.pretty_generate(object) + "\n")
    end
  end
end
