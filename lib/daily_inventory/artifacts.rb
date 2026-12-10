# frozen_string_literal: true

require 'fileutils'
require 'json'

module DailyInventory
  # Writes the three viewable window deliverables plus the evidence and
  # per-window histories. Every path is deterministic under the output root:
  #
  #   index.html
  #   ledger.json / ledger.csv / summary.json / run-evidence.json
  #   windows/<slug>.html / <slug>.json
  #   history/<slug>.jsonl
  #   evidence/bodies/<seq>-<station>-<slug>.json
  #   evidence/fetches/<seq>.json
  #   state/ledger-state.json
  class ArtifactStore
    attr_reader :root

    def initialize(root)
      @root = File.expand_path(root)
      FileUtils.mkdir_p([
        @root,
        File.join(@root, 'windows'),
        File.join(@root, 'history'),
        File.join(@root, 'evidence', 'bodies'),
        File.join(@root, 'evidence', 'fetches'),
        File.join(@root, 'state')
      ])
    end

    def write_json(relative_path, data)
      path = File.join(@root, relative_path)
      FileUtils.mkdir_p(File.dirname(path))
      File.write(path, JSON.pretty_generate(data, ascii_only: false) + "\n")
      path
    end

    def write_text(relative_path, text)
      path = File.join(@root, relative_path)
      FileUtils.mkdir_p(File.dirname(path))
      File.write(path, text)
      path
    end

    # Persists the raw body and the per-fetch evidence record. Returns the
    # relative body path used by HTML/JSON links.
    def persist_fetch(record, body)
      body_rel = format('evidence/bodies/%03d-%s-%s%s',
                        record.seq, safe_token(record.station),
                        safe_token(Codes.slug(record.window_key)),
                        extension_for(body))
      write_text(body_rel, body.to_s)

      fetch_rel = format('evidence/fetches/%03d.json', record.seq)
      write_json(fetch_rel, record.to_h)

      record.body_file = body_rel
      body_rel
    end

    def persist_predelivered(record, body)
      body_rel = format('evidence/bodies/%03d-%s-%s%s',
                        record.seq == 0 ? '000' : format('%03d', record.seq),
                        safe_token(record.station), safe_token(Codes.slug(record.window_key)),
                        extension_for(body))
      write_text(body_rel, body.to_s)
      write_json('evidence/fetches/000-predelivered.json', record.to_h)
      record.body_file = body_rel
      body_rel
    end

    def write_window(result, bodies:, timeline:)
      slug = Codes.slug(result.key)
      result.instance_variable_set(:@timeline, timeline)
      html = HtmlRenderer.render_window(result, generated_at: generated_at, bodies: bodies)
      write_text(File.join('windows', "#{slug}.html"), html)
      write_json(File.join('windows', "#{slug}.json"), result.to_h)
      write_history(slug, timeline)
      File.join('windows', "#{slug}.html")
    end

    def write_history(slug, events)
      path = File.join('history', "#{slug}.jsonl")
      content = events.map { |event| JSON.generate(event, ascii_only: false) }.join("\n") + "\n"
      write_text(path, content)
      path
    end

    def write_ledger(ledger)
      write_text('ledger.json', ledger.to_json_pretty)
      write_text('ledger.csv', ledger.to_csv)
      write_json(File.join('state', 'ledger-state.json'), ledger.to_h)
    end

    def write_run_evidence(config, records, transport)
      write_json('run-evidence.json', {
        scenario: config['name'] || 'daily-inventory-run',
        generated_at: generated_at,
        transport: transport.class.name,
        request_count: transport.requests.size,
        request_urls: transport.request_urls,
        requests: transport.requests.map { |req| { tag: req.tag, window_key: req.window_key, url: req.log_line } },
        records: records.map(&:to_h)
      })
    end

    def write_summary(summary, window_results)
      write_json('summary.json', summary)
      write_text('index.html', HtmlRenderer.render_index(window_results, summary: summary, generated_at: generated_at))
    end

    def generated_at
      @generated_at ||= Time.now.utc.iso8601(3)
    end

    private

    def safe_token(value)
      value.to_s.downcase.gsub(/[^a-z0-9]+/, '-').gsub(/\A-+|-+\z/, '')
    end

    def extension_for(body)
      stripped = body.to_s.lstrip
      return '.json' if stripped.start_with?('{', '[')
      return '.html' if stripped.match?(/<html|<!doctype/i)
      '.txt'
    end
  end
end
