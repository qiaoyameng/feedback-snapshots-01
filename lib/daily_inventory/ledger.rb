# frozen_string_literal: true

require 'csv'
require 'json'

module DailyInventory
  # One canonical ledger row per (region, date) window. Arrivals are recorded as
  # evidence; the ledger never appends a row per arrival. Two identical
  # official payloads deduplicate to one booking; two different payloads become
  # one conflict row that keeps every candidate instead of letting arrival
  # order pick a winner.
  class LedgerEntry
    attr_reader :key, :region, :date, :label, :status, :basis,
                :arrival_count, :content_groups, :sources, :resolution, :note, :booked_at

    def initialize(key:, status:, sources:, content_groups:, basis: 'fetched',
                   resolution: nil, note: '', booked_at: nil)
      @key = key
      @region, @date = key.to_s.split('-', 2)
      @label = Codes.window_label(key)
      @status = status
      @basis = basis
      @sources = sources
      @content_groups = content_groups
      @arrival_count = sources.size
      @resolution = resolution
      @note = note
      @booked_at = booked_at || Time.now.utc.iso8601(3)
    end

    def conflict?
      status == 'conflict'
    end

    def region_label
      Codes.region_label(region)
    end

    def date_label
      Codes.date_label(date)
    end

    # A ledger entry is exactly one booking for its window; duplicate arrivals
    # are collapsed into its sources/groups rather than creating more rows.
    def booking_count
      1
    end

    def to_h
      {
        key: key,
        region: region,
        region_label: Codes.region_label(region),
        date: date,
        date_label: Codes.date_label(date),
        label: label,
        status: status,
        status_label: status_label,
        basis: basis,
        booking_count: 1,
        arrival_count: arrival_count,
        unique_content_count: content_groups.size,
        resolution: resolution,
        note: note,
        booked_at: booked_at,
        sources: sources.map { |source| source.to_h },
        content_groups: content_groups.map { |group| group.to_h }
      }
    end

    def status_label
      case status
      when 'predelivered' then '旧站已交付（本次无额外请求）'
      when 'settled' then '正常结清'
      when 'deduplicated' then '多份一致，去重入账一次'
      when 'conflict' then '正式内容冲突，并列待裁'
      when 'unresolved' then '未取得有效正文'
      else status
      end
    end
  end

  class ContentGroup
    attr_reader :fingerprint, :rows, :source_seqs

    def initialize(fingerprint:, rows:, source_seqs:)
      @fingerprint = fingerprint
      @rows = rows
      @source_seqs = source_seqs
    end

    def to_h
      { 'fingerprint' => fingerprint, 'content_rows' => rows, 'source_seqs' => source_seqs }
    end
  end

  class Ledger
    def initialize
      @entries = {}
      @order = []
    end

    def entries
      @order.map { |key| @entries[key] }
    end

    def entry_for(key)
      @entries[key]
    end

    # Idempotent upsert: repeated arrivals for the same window replace the
    # derived row rather than adding a second booking.
    def book(entry)
      unless @entries.key?(entry.key)
        @entries[entry.key] = entry
        @order << entry.key
        return entry
      end
      @entries[entry.key] = entry
      entry
    end

    def size
      @entries.size
    end

    def keys
      @order.dup
    end

    def to_h
      {
        ledger: 'daily-inventory',
        generated_at: Time.now.utc.iso8601(3),
        booking_rule: 'one_ledger_row_per_region_date_window',
        entry_count: size,
        entries: entries.map(&:to_h)
      }
    end

    def to_json_pretty
      JSON.pretty_generate(to_h, ascii_only: false) + "\n"
    end

    def to_csv
      CSV.generate do |csv|
        csv << %w[window_key region date label status basis booking_count arrival_count unique_content_count resolution source_urls]
        entries.each do |entry|
          csv << [
            entry.key, entry.region, entry.date, entry.label, entry.status, entry.basis,
            1, entry.arrival_count, entry.content_groups.size, entry.resolution.to_s,
            entry.sources.map { |s| s.requested_url }.join(' | ')
          ]
        end
      end
    end
  end

  # Turns the full set of evidence records into per-window results and the
  # deduplicated ledger. Pure logic: safe to run over any permutation of
  # arrivals, which is what makes conflict detection independent of response
  # order.
  class Reconciler
    WindowResult = Struct.new(
      :key, :label, :status, :status_label, :request_count, :attempts,
      :matched, :misdeclared, :cross_arrivals, :ledger_entry, :conflict,
      keyword_init: true
    ) do
      def to_h
        {
          key: key,
          label: label,
          status: status,
          status_label: status_label,
          request_count: request_count,
          attempts: attempts,
          matched: matched,
          misdeclared: misdeclared,
          cross_arrivals: cross_arrivals,
          ledger_entry: ledger_entry&.to_h,
          conflict: conflict
        }
      end
    end

    Reconciliation = Struct.new(:window_results, :ledger, :anomalies, keyword_init: true)

    def reconcile(plan_windows, records)
      ledger = Ledger.new
      declared_groups = records.group_by { |record| record.declared_key }
      declared_groups.delete(nil)

      declared_groups.each do |key, group_records|
        ledger.book(build_entry(key, group_records))
      end

      anomalies = build_anomalies(plan_windows, records)
      results = plan_windows.map do |window_spec|
        build_window_result(window_spec, records, ledger)
      end

      Reconciliation.new(window_results: results, ledger: ledger, anomalies: anomalies)
    end

    private

    def build_entry(key, group_records)
      candidates = group_records.select { |record| record.declaration && record.body_sha256 }
        groups_map = candidates.group_by(&:content_fingerprint)

        content_groups = groups_map.map do |fingerprint, group_recs|
          rows = group_recs.first.declaration.content_rows || []
          ContentGroup.new(fingerprint: fingerprint, rows: rows, source_seqs: group_recs.map(&:seq))
        end.sort_by(&:fingerprint)

        sources = candidates.map { |record| SourceView.new(record) }
        predelivered = candidates.any? { |record| !record.request_performed }

        status, resolution, note =
          if candidates.empty?
            ['unresolved', nil, '所有来源均未返回可解析正文']
          elsif content_groups.size > 1
            ['conflict', nil,
             "两个或以上来源对 #{Codes.window_label(key)} 报告了不同正式内容；保留全部候选，不按响应先后取舍"]
          elsif predelivered
            ['predelivered', 'predelivered_single_booking',
             '该窗口旧站已交付，本次运行未为其发起额外请求；其余到达仅作佐证证据']
          elsif candidates.size > 1
            ['deduplicated', 'identical_content_deduplicated',
             '多份到达的正式内容指纹一致，账本只记一条']
          else
            ['settled', 'single_source', '单一来源正常结清']
          end

        LedgerEntry.new(
          key: key, status: status, sources: sources, content_groups: content_groups,
          basis: predelivered ? 'predelivered' : 'fetched',
          resolution: resolution, note: note
        )
    end

    def build_window_result(window_spec, records, ledger)
      key = window_spec['key']
      label = window_spec['label'] || Codes.window_label(key)
      tagged = records.select { |record| record.window_key == key }

      attempts = tagged.map do |record|
        record.evidence_summary.merge('classification' => classification(record))
      end
      matched = tagged.select { |record| record.declared_key == key }.map { |record| record.evidence_summary }
      misdeclared = tagged.select { |record| record.declared_key && record.declared_key != key }.map do |record|
        {
          'seq' => record.seq,
          'station' => record.station,
          'role' => record.role,
          'requested_url' => record.requested_url,
          'actual_url' => record.actual_url,
          'requested_window' => key,
          'declared_window' => record.declared_key,
          'declared_label' => Codes.window_label(record.declared_key),
          'date_raw' => record.declaration.date_raw,
          'date_label' => record.declaration.date_label,
          'body_file' => record.body_file,
          'note' => '请求面向该窗口，但正文自身声明的是另一个日期/地区'
        }
      end

      cross = records.select { |record| record.declared_key == key && record.window_key != key }.map do |record|
        record.evidence_summary.merge('requested_window' => record.window_key)
      end

      entry = ledger.entry_for(key)
      request_count = tagged.count { |record| record.request_performed }

      conflict =
        if entry&.conflict?
          {
            'reason' => 'different_official_content_from_sources',
            'rule' => 'conflict_is_reported_not_resolved_by_arrival_order',
            'groups' => entry.content_groups.map { |group| group.to_h.merge(
              'sources' => entry.sources.select { |s| s.fingerprint == group.fingerprint }.map(&:to_h)
            ) }
          }
        end

      status = entry&.status || (tagged.any? { |r| !r.ok } ? 'unresolved' : 'no_official_content')

      WindowResult.new(
        key: key, label: label, status: status,
        status_label: LedgerEntry.new(key: key, status: status, sources: [], content_groups: []).status_label,
        request_count: request_count, attempts: attempts, matched: matched,
        misdeclared: misdeclared, cross_arrivals: cross,
        ledger_entry: entry, conflict: conflict
      )
    end

    def build_anomalies(plan_windows, records)
      plan_keys = plan_windows.map { |w| w['key'] }
      records.filter_map do |record|
        next unless record.declared_key && plan_keys.include?(record.window_key) &&
                    record.declared_key != record.window_key
        {
          'type' => 'body_declaration_mismatch',
          'seq' => record.seq,
          'requested_window' => record.window_key,
          'declared_window' => record.declared_key,
          'requested_url' => record.requested_url,
          'body_file' => record.body_file
        }
      end
    end

    def classification(record)
      return 'transport_error' unless record.ok
      return 'undecidable_body' unless record.declaration&.declared_window_key
      record.declared_key == record.window_key ? 'declaration_matches_window' : 'declaration_mismatch'
    end
  end

  # Source view attached to ledger entries (keeps evidence URLs alongside the
  # booking).
  class SourceView
    attr_reader :seq, :station, :role, :method, :requested_url, :actual_url,
                :status, :requested_at, :completed_at, :transport,
                :body_sha256, :body_file, :fingerprint, :report_id,
                :declared_region, :declared_date, :request_performed

    def initialize(record)
      @seq = record.seq
      @station = record.station
      @role = record.role
      @method = record.method
      @requested_url = record.requested_url
      @actual_url = record.actual_url
      @status = record.status
      @requested_at = record.requested_at
      @completed_at = record.completed_at
      @transport = record.transport
      @body_sha256 = record.body_sha256
      @body_file = record.body_file
      @fingerprint = record.content_fingerprint
      @report_id = record.declaration&.report_id
      @declared_region = record.declaration&.region
      @declared_date = record.declaration&.date
      @request_performed = record.request_performed
    end

    def to_h
      {
        'seq' => seq,
        'station' => station,
        'role' => role,
        'method' => method,
        'requested_url' => requested_url,
        'actual_url' => actual_url,
        'status' => status,
        'requested_at' => requested_at,
        'completed_at' => completed_at,
        'transport' => transport,
        'body_sha256' => body_sha256,
        'body_file' => body_file,
        'fingerprint' => fingerprint,
        'report_id' => report_id,
        'declared_region' => declared_region,
        'declared_date' => declared_date,
        'request_performed' => request_performed
      }
    end
  end
end
