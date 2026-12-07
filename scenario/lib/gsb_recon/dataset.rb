# frozen_string_literal: true

require "csv"
require "json"
require "digest"
require "date"
require "fileutils"

module GsbRecon
  # Deterministic business dataset and the on-disk "FTP root" arrangement.
  #
  # Scenario calendar: ISO week 2026-W49 (2026-11-30 .. 2026-12-06).
  # Reporting window is four business days D1..D4.
  #
  # Arrangement ingredients required by the task:
  #   * two standalone complete daily reports      -> D1 (11-30), D4 (12-03)
  #   * one station-day split over two weekly files -> D2 (12-01) S02 shard1/2
  #   * one weekly withdrawal (v2 drops one day)   -> D3 (12-02) present in v1,
  #                                                  removed from v2, reverted to
  #                                                  the original daily report
  module Dataset
    WEEK = "2026-W49"
    CONTROL_PORT = 2121

    DATES = %w[2026-11-30 2026-12-01 2026-12-02 2026-12-03].freeze
    WEEKLY_D2 = "2026-12-01"
    WEEKLY_D3 = "2026-12-02"

    STATIONS = [
      { code: "S01", name: "一号站", base: 120 },
      { code: "S02", name: "二号站", base: 82 },
      { code: "S03", name: "三号站", base: 148 }
    ].freeze

    STATION_CODES = STATIONS.map { |station| station[:code] }.freeze

    DAILY_COLLECTED_AT = {
      "2026-11-30" => "2026-11-30T18:05:07+08:00",
      "2026-12-01" => "2026-12-01T18:06:02+08:00",
      "2026-12-02" => "2026-12-02T18:05:41+08:00",
      "2026-12-03" => "2026-12-03T18:04:55+08:00"
    }.freeze

    V1_SEALED_AT = "2026-12-06T20:10:00+08:00"
    V2_SEALED_AT = "2026-12-07T16:40:00+08:00"

    HOUR_FACTORS = [
      0.60, 0.55, 0.50, 0.50, 0.55, 0.70, 0.90, 1.10,
      1.25, 1.30, 1.20, 1.10, 1.00, 0.95, 1.00, 1.05,
      1.15, 1.30, 1.45, 1.50, 1.35, 1.10, 0.90, 0.70
    ].freeze

    def self.station_name(code)
      STATIONS.find { |station| station[:code] == code }&.fetch(:name) || code
    end

    # Deterministic hourly kWh reading for one station/day/hour.
    def self.hourly_kwh(date, station_code, hour)
      station = STATIONS.find { |item| item[:code] == station_code }
      seed = Date.parse(date).jd * 7 + station_code.bytes.sum * 13
      noise = (seed + hour * 131 + (hour * hour) % 17 + (hour % 3) * 7) % 41
      (station[:base] * HOUR_FACTORS[hour] + noise).round
    end

    # All 72 hourly rows (3 stations x 24 hours) for one date.
    def self.day_rows(date)
      rows = []
      STATION_CODES.each do |station_code|
        24.times do |hour|
          rows << [date, station_code, format("%02d", hour), hourly_kwh(date, station_code, hour)]
        end
      end
      rows
    end

    def self.rows_for_station_hours(date, station_code, hours)
      hours.map { |hour| [date, station_code, format("%02d", hour), hourly_kwh(date, station_code, hour)] }
    end

    def self.csv_bytes(rows)
      CSV.generate(headers: true, write_headers: true) do |csv|
        csv << %w[date station hour kwh]
        rows.each { |row| csv << row }
      end
    end

    def self.sha256(bytes)
      Digest::SHA256.hexdigest(bytes)
    end

    def self.manifest_json(manifest)
      JSON.pretty_generate(manifest) + "\n"
    end
  end

  # Builds the simulated FTP root tree. Stage v1 represents the moment the
  # first sealed weekly package is live; publish_v2! adds the corrected new
  # completed version that withdraws D3 and repoints CURRENT.
  class FixtureBuilder
    def initialize(root)
      @root = File.expand_path(root)
    end

    attr_reader :root

    def build_v1!
      FileUtils.rm_rf(@root)
      FileUtils.mkdir_p(@root)
      write_root_readme
      build_daily_reports
      build_weekly_v1
      write_current_pointer("2026-W49/v1")
      return self
    end

    def publish_v2!
      build_weekly_v2
      write_current_pointer("2026-W49/v2")
      return self
    end

    private

    def write_file(relative_path, content)
      full = File.join(@root, relative_path)
      FileUtils.mkdir_p(File.dirname(full))
      File.binwrite(full, content)
      full
    end

    def write_json(relative_path, object)
      write_file(relative_path, Dataset.manifest_json(object))
    end

    def write_root_readme
      text = <<~TXT
        GSB1109-PERSONAL-62848 FTP 场景根目录（模拟 FTP 服务器文件系统）
        ================================================================

        daily/                 采集时落地的原始日报，按日期分区，只增不改、永不删除。
        daily/YYYY-MM-DD/      当日全站点小时读数 CSV + collection.json 采集凭据。
        weekly/2026-W49/v1/    第 49 周第一完成版周封清单及其成员文件。
        weekly/2026-W49/v2/    第 49 周新版完成版：撤去 2026-12-02 一日。
        weekly/CURRENT         当前生效完成版次指针（内容为 week/version）。

        约定：周件只可替代“成员齐备、校验完整”的完整日期；
        站点当日被拆成多个成员文件时，必须合并全部分段并通过行数/哈希校验。
      TXT
      write_file("README.txt", text)
    end

    def build_daily_reports
      Dataset::DATES.each do |date|
        csv_bytes = Dataset.csv_bytes(Dataset.day_rows(date))
        csv_rel = "daily/#{date}/daily_report_#{date}.csv"
        write_file(csv_rel, csv_bytes)
        marker = {
          report_id: "DAILY-#{date}",
          kind: "daily-report",
          date: date,
          collected_at: Dataset::DAILY_COLLECTED_AT[date],
          collector: "daily-collector@ftp-ingest",
          path: csv_rel,
          file: File.basename(csv_rel),
          encoding: "UTF-8",
          columns: %w[date station hour kwh],
          stations: Dataset::STATION_CODES,
          expected_rows: 72,
          bytes: csv_bytes.bytesize,
          sha256: Dataset.sha256(csv_bytes)
        }
        write_json("daily/#{date}/collection.json", marker)
      end
    end

    def member_descriptor(path, content, partitions, expected_rows)
      {
        path: path,
        bytes: content.bytesize,
        sha256: Dataset.sha256(content),
        rows: expected_rows,
        partitions: partitions
      }
    end

    def partition(date, station, hours, shard_index: nil, shard_count: nil)
      descriptor = {
        date: date,
        station: station,
        hours: format_hours(hours),
        rows: hours.size
      }
      if shard_index
        descriptor[:shard_index] = shard_index
        descriptor[:shard_count] = shard_count
      end
      descriptor
    end

    def format_hours(hours)
      "#{format('%02d', hours.min)}-#{format('%02d', hours.max)}"
    end

    def d2_split_members(prefix, version)
      date = Dataset::WEEKLY_D2
      main_rows = Dataset.day_rows(date).reject { |row| row[1] == "S02" }
      main_csv = Dataset.csv_bytes(main_rows)
      main_path = "weekly/#{Dataset::WEEK}/v#{version}/#{prefix}_#{date}_main.csv"
      main_member = member_descriptor(
        File.basename(main_path), main_csv,
        [
          partition(date, "S01", 0..23),
          partition(date, "S03", 0..23)
        ],
        main_rows.size
      )
      write_file(main_path, main_csv)

      shard1_rows = Dataset.rows_for_station_hours(date, "S02", 0..11)
      shard1_csv = Dataset.csv_bytes(shard1_rows)
      shard1_path = "weekly/#{Dataset::WEEK}/v#{version}/#{prefix}_#{date}_S02_shard1.csv"
      shard1_member = member_descriptor(
        File.basename(shard1_path), shard1_csv,
        [partition(date, "S02", 0..11, shard_index: 1, shard_count: 2)],
        shard1_rows.size
      )
      write_file(shard1_path, shard1_csv)

      shard2_rows = Dataset.rows_for_station_hours(date, "S02", 12..23)
      shard2_csv = Dataset.csv_bytes(shard2_rows)
      shard2_path = "weekly/#{Dataset::WEEK}/v#{version}/#{prefix}_#{date}_S02_shard2.csv"
      shard2_member = member_descriptor(
        File.basename(shard2_path), shard2_csv,
        [partition(date, "S02", 12..23, shard_index: 2, shard_count: 2)],
        shard2_rows.size
      )
      write_file(shard2_path, shard2_csv)

      [main_member, shard1_member, shard2_member]
    end

    def build_weekly_v1
      version_dir = "weekly/#{Dataset::WEEK}/v1"
      d2_members = d2_split_members("w49_v1", 1)

      d3 = Dataset::WEEKLY_D3
      d3_rows = Dataset.day_rows(d3)
      d3_csv = Dataset.csv_bytes(d3_rows)
      d3_name = "w49_v1_#{d3}_all.csv"
      write_file("#{version_dir}/#{d3_name}", d3_csv)
      d3_member = member_descriptor(
        d3_name, d3_csv,
        Dataset::STATION_CODES.map { |code| partition(d3, code, 0..23) },
        d3_rows.size
      )

      manifest = {
        package: "weekly-sealed-list",
        week: Dataset::WEEK,
        version: 1,
        status: "sealed",
        completed: true,
        sealed_at: Dataset::V1_SEALED_AT,
        supersedes: nil,
        partition_granularity: %w[date station shard],
        member_count: 4,
        members: d2_members + [d3_member],
        coverage: [
          { date: Dataset::WEEKLY_D2, stations: Dataset::STATION_CODES.dup },
          { date: Dataset::WEEKLY_D3, stations: Dataset::STATION_CODES.dup }
        ]
      }
      write_json("#{version_dir}/MANIFEST.json", manifest)
    end

    def build_weekly_v2
      version_dir = "weekly/#{Dataset::WEEK}/v2"
      d2_members = d2_split_members("w49_v2", 2)

      manifest = {
        package: "weekly-sealed-list",
        week: Dataset::WEEK,
        version: 2,
        status: "sealed",
        completed: true,
        sealed_at: Dataset::V2_SEALED_AT,
        supersedes: 1,
        partition_granularity: %w[date station shard],
        member_count: 3,
        withdrawn_dates: [Dataset::WEEKLY_D3],
        change_note: "新版完成版次撤去 2026-12-02 全部周件分区；该日报表回退到采集时落地的原始日报。",
        members: d2_members,
        coverage: [
          { date: Dataset::WEEKLY_D2, stations: Dataset::STATION_CODES.dup }
        ]
      }
      write_json("#{version_dir}/MANIFEST.json", manifest)
    end

    def write_current_pointer(pointer)
      write_file("weekly/CURRENT", "#{pointer}\n")
    end
  end
end
