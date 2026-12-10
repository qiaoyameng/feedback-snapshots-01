# frozen_string_literal: true

require "csv"
require "json"
require "yaml"
require_relative "headers"
require_relative "model"

module WipMerge
  # Parsed job directory: immutable events plus the auxiliary evidence tables.
  class Ingestion
    attr_reader :job_dir
    attr_accessor :events, :signs, :corrections, :declarations, :attributions,
                  :published, :expected_keys, :receipts, :skipped, :config,
                  :correction_overrides

    def initialize(job_dir:, config: {})
      @job_dir = job_dir
      @config = config
      @events = []
      @signs = []
      @corrections = []
      @declarations = []
      @attributions = []
      @published = []
      @expected_keys = []
      @receipts = []
      @skipped = []
      @correction_overrides = {}
    end

    def files_read
      receipts.map(&:path)
    end

    def work_orders
      events.map(&:work_order).concat(expected_keys.map { |k| k[:work_order] }).compact.uniq.sort
    end
  end

  module Ingest
    module_function

    SOURCE_EXTS = %w[.csv .tsv .txt .json .jsonl .ndjson].freeze

    def run(job_dir, output_dir = nil, config = {})
      job_dir = File.expand_path(job_dir)
      ing = Ingestion.new(job_dir: job_dir, config: config || {})
      config = ing.config
      if config.empty? && File.file?(File.join(job_dir, "wip_merge.yml"))
        config = load_config(File.join(job_dir, "wip_merge.yml"))
        ing.config = config
      end

      discover(job_dir, output_dir).each do |path|
        read_and_route(path, ing, config)
      rescue StandardError => e
        ing.skipped << { path: path, rel_path: relative(path, job_dir), error: "#{e.class}: #{e.message}" }
      end
      annotate_receipts!(ing)
      build_correction_overrides!(ing)
      ing
    end

    # Attach the work orders each actually-read volume contributed to, so the
    # read receipts prove the reconciliation scope without re-reading volumes.
    def annotate_receipts!(ing)
      by_rel = ing.receipts.each_with_object({}) { |r, h| h[r.rel_path] = r }
      ing.events.each do |e|
        r = by_rel[e.source_rel]
        next unless r
        r.work_orders << e.work_order unless r.work_orders.include?(e.work_order)
      end
      ing.expected_keys.each do |k|
        r = by_rel[k[:source_rel]]
        next unless r
        r.work_orders << k[:work_order] unless r.work_orders.include?(k[:work_order])
      end
      (ing.signs + ing.corrections + ing.declarations).each do |rec|
        r = by_rel[rec.source_rel]
        next unless r && rec.work_order && !r.work_orders.include?(rec.work_order)
        r.work_orders << rec.work_order
      end
      ing.published.each do |p|
        r = by_rel[p.source_rel]
        next unless r && p.work_order && !r.work_orders.include?(p.work_order)
        r.work_orders << p.work_order
      end
    end

    def load_config(path)
      raw = YAML.load_file(path) || {}
      cfg = { site_files: {}, role_files: {} }
      (raw["sites"] || {}).each do |site, patterns|
        cfg[:site_files][site.to_s.upcase] = expand_patterns(patterns, File.dirname(path))
      end
      (raw["roles"] || {}).each do |role, patterns|
        cfg[:role_files][role.to_sym] = expand_patterns(patterns, File.dirname(path))
      end
      cfg
    end

    def expand_patterns(patterns, base_dir)
      Array(patterns).flat_map { |pat| Dir.glob(File.join(base_dir, pat)) }.map { |p| File.expand_path(p) }.uniq
    end

    def discover(job_dir, output_dir)
      out_abs = output_dir ? File.expand_path(output_dir) : nil
      Dir.glob(File.join(job_dir, "**", "*")).select do |p|
        File.file?(p) && SOURCE_EXTS.include?(File.extname(p).downcase)
      end.reject do |p|
        next true if p.include?("/.git/")
        if out_abs
          expanded = File.expand_path(p)
          next true if expanded == out_abs || expanded.start_with?(out_abs + File::SEPARATOR)
        end
        false
      end.sort
    end

    def relative(path, base)
      path = File.expand_path(path)
      base = File.expand_path(base)
      path.start_with?(base + File::SEPARATOR) ? path[(base.length + 1)..] : path
    end

    # ---- reading ---------------------------------------------------------

    def read_table(path)
      ext = File.extname(path).downcase
      if ext == ".json"
        return read_json_records(path, jsonl: false)
      end
      if ext == ".jsonl" || ext == ".ndjson"
        return read_json_records(path, jsonl: true)
      end

      sep = ext == ".tsv" ? "\t" : sniff_delimiter(path)
      bytes = File.binread(path)
      sha = Digest::SHA256.hexdigest(bytes)
      data = bytes.force_encoding("UTF-8").sub(/\A﻿/, "")
      table =
        begin
          CSV.parse(data, headers: true, col_sep: sep, liberal_parsing: true, skip_blanks: true)
        rescue CSV::MalformedCSVError
          CSV.parse(data, headers: true, col_sep: ",", liberal_parsing: true, skip_blanks: true)
        end
      headers = table.headers.compact.map(&:to_s).map(&:strip)
      records = table.map do |row|
        headers.each_with_object({}) { |h, acc| acc[h] = row[h].to_s }
      end
      { headers: headers, records: records, delimiter: sep, sha256: sha, json: false }
    end

    def sniff_delimiter(path)
      first = File.open(path, "rb") { |f| f.readline } rescue ""
      first = first.to_s
      return "\t" if first.include?("\t") && first.count("," ) < first.count("\t")
      return ";" if first.count(";") > first.count(",")
      ","
    end

    def read_json_records(path, jsonl:)
      bytes = File.binread(path)
      sha = Digest::SHA256.hexdigest(bytes)
      records =
        if jsonl
          bytes.force_encoding("UTF-8").lines.map { |l| JSON.parse(l) rescue nil }.compact
        else
          parsed = JSON.parse(bytes.force_encoding("UTF-8"))
          case parsed
          when Array then parsed
          when Hash
            parsed["records"] || parsed["rows"] || parsed["data"] || parsed["items"] || [parsed]
          else
            []
          end
        end
      records = records.map { |r| r.transform_keys(&:to_s) } if records.all? { |r| r.is_a?(Hash) }
      headers = records.flat_map(&:keys).uniq
      { headers: headers, records: records, delimiter: nil, sha256: sha, json: true }
    end

    # ---- routing ---------------------------------------------------------

    def read_and_route(path, ing, config)
      rel = relative(path, ing.job_dir)
      table = read_table(path)
      headers = table[:headers]
      cmap = Headers.column_map(headers)
      site = site_for(path, rel, table, cmap, config)

      role =
        if under?(rel, %w[published prior publications])
          :published
        elsif role_file?(config, :signoffs, path) || (cmap[:old_occurrence_id] && cmap[:receiving_occurrence_id])
          :signoffs
        elsif role_file?(config, :corrections, path) || filename_matches?(rel, %w[订正 更正 correction]) ||
              (cmap[:correction_id] && (cmap[:approved_occurrence_id] || cmap[:approved_shift]))
          :corrections
        elsif role_file?(config, :attributions, path) || filename_matches?(rel, %w[列归属 宽表列 attribution])
          :attributions
        elsif role_file?(config, :relinks, path) || filename_matches?(rel, %w[重关联 新表 宣告 relink declaration]) ||
              cmap[:declaration_id]
          :relinks
        elsif filename_matches?(rel, %w[在制工单 工单清单 工单主数据 wip_order workorder_list]) ||
              (cmap[:work_order] && (headers.any? { |h| h.include?("应报") || h.include?("责任") }))
          :expected
        else
          :operations
        end

      basename = File.basename(path)
      case role
      when :published then parse_published(path, rel, table, cmap, ing)
      when :signoffs then parse_signs(path, rel, basename, table, cmap, ing, site)
      when :corrections then parse_corrections(path, rel, basename, table, cmap, ing, site)
      when :attributions then parse_attributions(path, rel, basename, table, cmap, ing, site)
      when :relinks then parse_declarations(path, rel, basename, table, cmap, ing, site)
      when :expected then parse_expected(path, rel, basename, table, cmap, ing)
      else parse_operations(path, rel, table, cmap, ing, site)
      end

      add_receipt(path, rel, table, role, ing)
    end

    def under?(rel, dirs)
      parts = rel.split("/")
      dirs.any? { |d| parts.include?(d) }
    end

    def filename_matches?(rel, needles)
      low = rel.downcase
      needles.any? { |n| low.include?(n.downcase) }
    end

    def role_file?(config, role, path)
      Array(config.dig(:role_files, role)).include?(File.expand_path(path))
    end

    def site_for(path, rel, table, cmap, config)
      configured = config.dig(:site_files) || {}
      configured.each do |site, files|
        return site if Array(files).include?(File.expand_path(path))
      end
      text = rel + " " + table[:headers].join(" ")
      Headers.site_from_text(text)
    end

    def add_receipt(path, rel, table, role, ing)
      ing.receipts << ReadReceipt.new(
        path: File.expand_path(path),
        rel_path: rel,
        kind: File.extname(path).downcase.sub(/^\./, ""),
        sha256: table[:sha256],
        size_bytes: File.size(path),
        mtime_utc: File.mtime(path).utc,
        delimiter: table[:delimiter],
        header_count: table[:headers].size,
        data_rows: table[:records].size,
        records: table[:records].size,
        read_at_utc: Time.now.utc,
        role: role.to_s,
        work_orders: [],
        note: table[:json] ? "JSON/JSONL records" : nil
      )
    end

    def cell(row, cmap, field)
      raw = cmap[field]
      raw ? row[raw].to_s : ""
    end

    def row_ref(basename, index, column = nil)
      column ? "#{basename}:#{index}!#{column}" : "#{basename}:#{index}"
    end

    # ---- operational tables (wide A / long B) ----------------------------

    def parse_operations(path, rel, table, cmap, ing, file_site)
      basename = File.basename(path)
      wide_cols = wide_columns(table[:headers])
      if cmap[:kind].nil? && wide_cols.any?
        parse_wide(path, rel, basename, table, cmap, wide_cols, ing, file_site)
      else
        parse_long(path, rel, basename, table, cmap, ing, file_site)
      end
    end

    def wide_columns(headers)
      headers.reject { |h| Headers.field_for(h) }.select do |h|
        n = Headers.normalize(h)
        next false if n =~ /(时间|时刻|time|at|发生号|编号|流水号|occurrenceid|recordid)\z/i
        has_step = Headers::STEP_KEYWORDS.any? { |kw| h.include?(kw) }
        has_step && (Headers.shift_from_header(h) || h =~ /复检|工序|步骤|操作/)
      end
    end

    def companion_header(value_header, headers, kind)
      vstem = Headers.normalize(value_header)
      headers.find do |h|
        n = Headers.normalize(h)
        next false if n == vstem
        is_id = n.end_with?("发生号") || n.end_with?("编号") || n.include?("occurrenceid")
        is_time = n.include?("时间") || n.include?("时刻") || n.include?("time") || n.end_with?("at")
        (kind == :id ? is_id : is_time) && n.include?(vstem)
      end
    end

    def parse_wide(path, rel, basename, table, cmap, wide_cols, ing, file_site)
      table[:records].each_with_index do |row, idx|
        data_index = idx + 1
        wo = cell(row, cmap, :work_order)
        next if wo.empty?
        order_no = cell(row, cmap, :source_order_no)
        order_no = wo if order_no.empty?
        station = cell(row, cmap, :station)
        row_shift = Headers.canonical_shift(cell(row, cmap, :shift))
        row_confirmed = Headers.parse_utc(cell(row, cmap, :confirmed_at))
        row_date = Headers.business_date_of(cell(row, cmap, :business_date), row_confirmed)
        row_site = Headers.site_from_text(cell(row, cmap, :site)) || file_site || "A"

        wide_cols.each do |col|
          step = Headers.canonical_step(Headers.step_from_header(col))
          shift = Headers.shift_from_header(col) || row_shift
          date = row_date
          value = row[col].to_s
          id_col = companion_header(col, table[:headers], :id)
          time_col = companion_header(col, table[:headers], :time)
          companion_id = id_col ? row[id_col].to_s.strip : ""
          companion_time = time_col ? Headers.parse_utc(row[time_col].to_s) : nil

          if value.strip.empty? && companion_id.empty?
            # Blank wide cell: no occurrence was reported in that cell. The
            # expected universe is supplied by the WIP roster / prior
            # publication and by observed records; a blank cell alone does
            # not invent a new progress key.
            next
          end

          segments = expand_cell(value)
          segments.each do |seg|
            seg_shift = Headers.canonical_shift(seg[:shift]) || shift
            seg_date = seg[:business_date] || date
            confirmed = seg[:confirmed_at] || companion_time || row_confirmed || Time.now.utc
            occ_id = seg[:occurrence_id] || companion_id || Headers.extract_id(seg[:text])
            kind = seg[:kind] || :complete
            signed = seg[:signed] || Headers.truthy?(row[cmap[:signed]].to_s) if cmap[:signed]
            signed = true if seg[:signed]
            ing.events << build_event(
              site: row_site, source_file: path, source_rel: rel, source_row: data_index,
              source_column: col, source_ref: row_ref(basename, data_index, col),
              order_no: order_no, work_order: wo, station: station, step: step,
              process_code: process_code_from_header(col).then { |c| c.empty? ? seg[:process_code] : c },
              shift: seg_shift, business_date: seg_date, occurrence_id: occ_id,
              ref_occurrence_id: seg[:ref_occurrence_id], kind: kind,
              result_text: seg[:text], confirmed_at: confirmed, event_at: seg[:event_at],
              signed: !!signed, signer: cell(row, cmap, :signer), raw: row
            )
          end
        end
      end
    end

    def process_code_from_header(header)
      if (m = header.match(/([A-Za-z]{1,6}[-_]?\d{2,}[A-Za-z0-9\-_]*)/))
        m[1]
      else
        ""
      end
    end

    # Expand one wide cell. Plain cells are one occurrence; bundled segment
    # cells (newline or record-like separators) become several occurrences,
    # which is how one wide column can carry two shifts' segmented handoff.
    def expand_cell(value)
      text = value.to_s
      lines = text.split(/\r?\n/).map(&:strip).reject(&:empty?)
      candidates =
        if lines.size > 1
          lines
        elsif text =~ /[;；]/ && text.split(/[;；]/).count { |s| s =~ /白班|夜班|发生号|完成|签收|返工|退回/ } > 1
          text.split(/[;；]/).map(&:strip).reject(&:empty?)
        else
          [text]
        end
      candidates.map { |seg| parse_segment(seg) }
    end

    def parse_segment(seg)
      confirmed =
        if (m = seg.match(/(?:来件确认(?:时间|时刻)?|确认时间|时间)\s*[=:：]?\s*(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)/))
          Headers.parse_utc(m[1])
        elsif (m = seg.match(/(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:Z)?)/))
          Headers.parse_utc(m[1])
        end
      occ =
        if (m = seg.match(/发生号\s*[=:：]?\s*([A-Za-z0-9][A-Za-z0-9\-_]+)/))
          m[1]
        else
          Headers.extract_id(seg)
        end
      code =
        if (m = seg.match(/(?:原工序号|工序号)\s*[=:：]?\s*([A-Za-z0-9\-_]+)/))
          m[1]
        else
          ""
        end
      bdate =
        if (m = seg.match(/业务日\s*[=:：]?\s*(\d{4}-\d{2}-\d{2})/))
          m[1]
        end
      signed = !!(seg =~ /签收\s*[=:：]?\s*(是|已签收|已签|true|1|√|✓)/i) || seg.include?("已签收")
      # The "签收=是" marker is sign-off evidence, not a re-sign operation;
      # classify the occurrence from its operation wording after removing it.
      kind_text = seg.gsub(/签收\s*[=:：]?\s*(?:是|已签收|已签|未签|否|true|1|√|✓)/i, " ")
      {
        text: seg,
        shift: Headers.shift_from_header(seg),
        business_date: bdate,
        occurrence_id: occ,
        process_code: code,
        ref_occurrence_id: (seg.match(/关联发生号\s*[=:：]?\s*([A-Za-z0-9\-_]+)/) || [])[1],
        confirmed_at: confirmed,
        event_at: nil,
        signed: signed,
        kind: Headers.kind_from_text(kind_text) || :complete
      }
    end

    def parse_long(path, rel, basename, table, cmap, ing, file_site)
      table[:records].each_with_index do |row, idx|
        data_index = idx + 1
        wo = cell(row, cmap, :work_order)
        next if wo.empty?
        order_no = cell(row, cmap, :source_order_no)
        order_no = wo if order_no.empty?
        kind_text = cell(row, cmap, :kind)
        kind = Headers.kind_from_text(kind_text)
        kind ||= Headers.kind_from_text(cell(row, cmap, :note)) || :complete
        confirmed = Headers.parse_utc(cell(row, cmap, :confirmed_at)) || Time.now.utc
        signed_text = cell(row, cmap, :signed)
        signed = Headers.truthy?(signed_text) || signed_text =~ /已签|签收/ || kind == :sign
        site = Headers.site_from_text(cell(row, cmap, :site)) || file_site || "B"
        occ_id = cell(row, cmap, :occurrence_id) || Headers.extract_id(kind_text)
        ing.events << build_event(
          site: site, source_file: path, source_rel: rel, source_row: data_index,
          source_column: cmap[:kind],
          source_ref: row_ref(basename, data_index),
          order_no: order_no, work_order: wo,
          station: cell(row, cmap, :station),
          step: Headers.canonical_step(cell(row, cmap, :step).then { |v| v.empty? ? "复检" : v }),
          process_code: cell(row, cmap, :process_code),
          shift: Headers.canonical_shift(cell(row, cmap, :shift)),
          business_date: Headers.business_date_of(cell(row, cmap, :business_date), confirmed),
          occurrence_id: occ_id,
          ref_occurrence_id: cell(row, cmap, :ref_occurrence_id),
          kind: kind, result_text: kind_text, confirmed_at: confirmed,
          event_at: Headers.parse_utc(cell(row, cmap, :event_at)),
          signed: !!signed, signer: cell(row, cmap, :signer), raw: row
        )
      end
    end

    def build_event(attrs)
      uid = [attrs[:site], attrs[:source_rel], attrs[:source_row], attrs[:source_column],
             attrs[:occurrence_id] || attrs[:result_text]].join("|").hash.abs.to_s(36)
      Event.new(attrs.merge(uid: uid))
    end

    # ---- auxiliary evidence tables ---------------------------------------

    def parse_signs(path, rel, basename, table, cmap, ing, file_site)
      table[:records].each_with_index do |row, idx|
        next if row.empty?
        data_index = idx + 1
        status_text = [cell(row, cmap, :signed), row["签单状态"].to_s, row["状态"].to_s].find { |v| !v.to_s.empty? }
        signed = Headers.truthy?(status_text) || status_text.to_s =~ /已签|签收|批准/
        ing.signs << LinkSign.new(
          id: cell(row, cmap, :sign_doc_id) || "#{basename}##{data_index}",
          source_file: path, source_rel: rel, source_row: data_index,
          work_order: cell(row, cmap, :work_order),
          station: cell(row, cmap, :station),
          step: Headers.canonical_step(cell(row, cmap, :step).then { |v| v.empty? ? "复检" : v }),
          old_occurrence_id: cell(row, cmap, :old_occurrence_id),
          receiving_occurrence_id: cell(row, cmap, :receiving_occurrence_id),
          business_shift: cell(row, cmap, :shift).then { |v| v.empty? ? cell(row, cmap, :approved_shift) : v },
          signed: !!signed,
          signer: cell(row, cmap, :signer),
          confirmed_at: Headers.parse_utc(cell(row, cmap, :confirmed_at)),
          raw: row
        )
      end
    end

    def parse_corrections(path, rel, basename, table, cmap, ing, file_site)
      table[:records].each_with_index do |row, idx|
        data_index = idx + 1
        approved_text = cell(row, cmap, :approval_status)
        approved = Headers.truthy?(approved_text) || approved_text =~ /已批准|批准|核准|通过/ ||
                   row.values.any? { |v| v =~ /已批准|批准/ }
        occ = cell(row, cmap, :approved_occurrence_id)
        occ = cell(row, cmap, :occurrence_id) if occ.empty?
        approved_shift = Headers.canonical_shift(cell(row, cmap, :approved_shift))
        ing.corrections << Correction.new(
          id: cell(row, cmap, :correction_id) || "#{basename}##{data_index}",
          source_file: path, source_rel: rel, source_row: data_index,
          work_order: cell(row, cmap, :work_order),
          station: cell(row, cmap, :station),
          step: Headers.canonical_step(cell(row, cmap, :step).then { |v| v.empty? ? "复检" : v }),
          process_code: cell(row, cmap, :process_code),
          occurrence_id: occ,
          shift: Headers.canonical_shift(cell(row, cmap, :shift)),
          approved: !!approved,
          corrected_shift: Headers.canonical_shift(cell(row, cmap, :corrected_shift)),
          approved_shift: approved_shift,
          confirmed_at: Headers.parse_utc(cell(row, cmap, :confirmed_at)),
          raw: row
        )
      end
    end

    def parse_attributions(path, rel, basename, table, cmap, ing, file_site)
      table[:records].each_with_index do |row, idx|
        col = cell(row, cmap, :column_name) || row["宽表列名"].to_s || row["列名"].to_s
        allowed = cell(row, cmap, :split_segments).then { |v| v.empty? ? row["可归班次"].to_s : v }
        approved = cell(row, cmap, :approved_shifts).then { |v| v.empty? ? row["订正批准班次"].to_s : v }
        ing.attributions << {
          source_file: path, source_rel: rel, source_row: idx + 1,
          file_name: cell(row, cmap, :file_name) || row["文件名"].to_s,
          column: col,
          process_code: cell(row, cmap, :process_code) || row["原工序号"].to_s,
          allowed_shifts: allowed,
          approved_shift: Headers.canonical_shift(approved),
          correction_id: cell(row, cmap, :correction_id),
          raw: row
        }
      end
    end

    def parse_declarations(path, rel, basename, table, cmap, ing, file_site)
      table[:records].each_with_index do |row, idx|
        data_index = idx + 1
        shifts_text = [cell(row, cmap, :shift), row["涉及班次"].to_s, row["班次"].to_s].reject(&:empty?).first.to_s
        shifts = shifts_text.scan(/白班|夜班|日班|晚班/).map { |s| Headers.canonical_shift(s) }.uniq
        old_text = [cell(row, cmap, :old_occurrence_id), row["涉及旧发生号"].to_s, row["旧发生号"].to_s].reject(&:empty?).first.to_s
        old_ids = old_text.split(/[,，;；\s\/+]+/).reject(&:empty?)
        recv = cell(row, cmap, :receiving_occurrence_id) || row["接收发生号"].to_s
        ing.declarations << RelinkDecl.new(
          id: cell(row, cmap, :declaration_id) || "#{basename}##{data_index}",
          source_file: path, source_rel: rel, source_row: data_index,
          work_order: cell(row, cmap, :work_order),
          station: cell(row, cmap, :station),
          step: Headers.canonical_step(cell(row, cmap, :step).then { |v| v.empty? ? "复检" : v }),
          process_code: cell(row, cmap, :process_code) || row["原工序号"].to_s,
          shifts: shifts,
          old_occurrence_ids: old_ids,
          receiving_occurrence_id: recv,
          declaration_text: cell(row, cmap, :note),
          confirmed_at: Headers.parse_utc(cell(row, cmap, :confirmed_at)),
          raw: row
        )
      end
    end

    def parse_expected(path, rel, basename, table, cmap, ing)
      table[:records].each_with_index do |row, idx|
        wo = cell(row, cmap, :work_order)
        next if wo.empty?
        ing.expected_keys << {
          work_order: wo,
          station: cell(row, cmap, :station),
          step: Headers.canonical_step(cell(row, cmap, :step).then { |v| v.empty? ? "复检" : v }),
          shift: Headers.canonical_shift(cell(row, cmap, :shift)),
          business_date: Headers.business_date_of(cell(row, cmap, :business_date), nil),
          site: Headers.site_from_text(row["责任站点"].to_s + row["工厂"].to_s) || "",
          source_rel: rel, source_row: idx + 1, column: nil, reason: "wip_roster"
        }
      end
    end

    def parse_published(path, rel, table, cmap, ing)
      pub_id = cell(table[:records].first || {}, cmap, :publication_id) rescue nil
      table[:records].each_with_index do |row, idx|
        wo = cell(row, cmap, :work_order)
        next if wo.empty?
        pub_at = Headers.parse_utc(cell(row, cmap, :published_at)) ||
                 Headers.parse_utc(row["发布时间(UTC)"].to_s) || Headers.parse_utc(row["发布时间"].to_s)
        status_text = cell(row, cmap, :prior_status) || row["已发布状态"].to_s || row["状态"].to_s
        status =
          case status_text
          when /已完成|completed/i then WipMerge::STATUS_COMPLETED
          when /已返工|返工|reworked|reopen/i then WipMerge::STATUS_REWORKED
          when /无报告|未上报|missing|no_?report/i then WipMerge::STATUS_NO_REPORT
          else status_text
          end
        ing.published << PublishedRow.new(
          publication_id: pub_id || File.basename(path, ext: false),
          published_at: pub_at,
          source_rel: rel,
          work_order: wo,
          station: cell(row, cmap, :station),
          step: Headers.canonical_step(cell(row, cmap, :step).then { |v| v.empty? ? "复检" : v }),
          shift: Headers.canonical_shift(cell(row, cmap, :shift)),
          business_date: Headers.business_date_of(cell(row, cmap, :business_date), pub_at),
          status: status,
          link_group: cell(row, cmap, :group_key) || row["关联组"].to_s,
          link_decision: cell(row, cmap, :link_decision) || row["当时关联决定"].to_s,
          raw: row
        )
      end
    end

    # An approved single-shift correction is an override scoped to exactly the
    # named signed occurrence and its approved shift. It never touches the paired
    # occurrence and never creates a cross-shift merge by itself. Raw source rows
    # are never rewritten; the override is applied at keying time.
    def build_correction_overrides!(ing)
      ing.corrections.each do |corr|
        next unless corr.approved && !corr.occurrence_id.to_s.strip.empty?
        new_shift = corr.corrected_shift || corr.shift
        next if new_shift.to_s.strip.empty?
        ing.correction_overrides[corr.occurrence_id] = {
          shift: new_shift,
          correction_id: corr.id,
          approved_shift: corr.approved_shift,
          source_ref: "#{corr.source_rel}:#{corr.source_row}"
        }
      end
    end
  end
end
