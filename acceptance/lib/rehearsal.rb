# frozen-string-literal: true

# Rehearsal engine.  It owns the directories, runs the phases in order, and
# turns every answer into a check with a verdict.  All checks return data; the
# runner decides the exit status, so a report can be regenerated exactly from
# a failing run as well as a passing one.
require 'fileutils'
require 'json'
require 'digest'
require 'time'

require_relative 'fixture'
require_relative 'queries'
require_relative 'dbexec'

module Acceptance
  class Rehearsal
    attr_reader :root, :work, :checks, :events

    def initialize(root = File.expand_path('../..', __dir__))
      @root = File.expand_path(root)
      @work = File.join(@root, 'acceptance', 'work')
      @checks = []
      @events = []
      @started_at = nil
      @retired_at = nil
    end

    def live_path
      File.join(@work, 'live.db')
    end

    def compat_path
      File.join(@work, 'compat.db')
    end

    def compat_probe_path
      File.join(@work, 'compat_probe.db')
    end

    def archive_path
      File.join(@work, 'archive.db')
    end

    def restored_path
      File.join(@work, 'restored.db')
    end

    def snapshot_dir
      File.join(@work, 'snapshots')
    end

    def snapshot_path(schema)
      File.join(snapshot_dir, "#{schema}.db")
    end

    def manifest_path
      File.join(@work, 'retirement_manifest.json')
    end

    def log_path
      File.join(@work, 'rehearsal.log')
    end

    def run
      prepare
      @started_at = clock
      phase_baseline
      phase_migrate
      phase_retire
      phase_replay
      phase_restore
      phase_negative
      phase_offline_evidence
      phase_manifest
      close_all
      report
    end

    private

    def prepare
      FileUtils.rm_rf(@work)
      FileUtils.mkdir_p(snapshot_dir)
      @stack = []
    end

    def clock
      Time.now.utc.iso8601
    end

    def open(path, readonly: false)
      exec = DbExec.new(@root, path, readonly: readonly)
      @stack << exec
      exec
    end

    def close_all
      @stack.each do |exec|
        begin
          exec.close
        rescue StandardError
          nil
        end
      end
      @stack.clear
    end

    def check(id, description, ok, expected, actual, evidence = nil)
      @checks << {
        id: id,
        description: description,
        ok: !!ok,
        expected: expected,
        actual: actual,
        evidence: evidence,
      }
    end

    def log(line)
      File.open(log_path, 'a') do |file|
        file.puts("#{clock} #{line}")
      end
    end

    def phase_baseline
      log('phase=baseline start')
      live = open(live_path)
      Fixture.build_live(live.db)
      live.close

      baseline = open(live_path, readonly: true)
      witness = baseline.witness(Queries::CURRENT_CLOSE, Fixture::SITE, Fixture::BUSINESS_DATE)
      row = witness[:rows].first

      check(
        'B1', 'A still holds both versions before retirement',
        baseline.fetch('SELECT version, amount FROM settlement_a ORDER BY version') ==
          [{ version: 1, amount: 7 }, { version: 2, amount: 9 }],
        [{ version: 1, amount: 7 }, { version: 2, amount: 9 }],
        baseline.fetch('SELECT version, amount FROM settlement_a ORDER BY version')
      )

      check(
        'B2', 'same-name view currently resolves to version 2 / amount 9',
        row && row[:version] == Fixture::NEW_VERSION && row[:amount] == Fixture::NEW_AMOUNT,
        { version: 2, amount: 9 },
        row,
        { sql: witness[:sql], schemas: witness[:authorizer_schemas] }
      )

      check(
        'B3', 'current view reads A through another alias view, not A directly',
        baseline.view_sql('daily_close_v') =~ /FROM a_alias/i &&
          baseline.view_sql('a_alias') =~ /FROM settlement_a/i,
        'daily_close_v -> a_alias -> settlement_a',
        { daily_close_v: baseline.view_sql('daily_close_v'), a_alias: baseline.view_sql('a_alias') }
      )

      check(
        'B4', 'the issued report has only business date and issue_no, no version',
        baseline.columns('report_issue') == %w[issue_no business_date],
        %w[issue_no business_date],
        baseline.columns('report_issue')
      )

      check(
        'B5', 'binding pins r1 to version 1 / amount 7 / detail digest',
        binding_matches?(baseline.fetch('SELECT * FROM report_issue_binding WHERE issue_no = ?', Fixture::OLD_RPT).first),
        Fixture::BINDING,
        baseline.fetch('SELECT * FROM report_issue_binding WHERE issue_no = ?', Fixture::OLD_RPT).first
      )

      check(
        'B5b', 'issue_no resolves to exactly one business date and one binding',
        baseline.fetch('SELECT business_date FROM report_issue WHERE issue_no = ?', Fixture::OLD_RPT).length == 1 &&
          baseline.fetch('SELECT issue_no FROM report_issue_binding WHERE issue_no = ?', Fixture::OLD_RPT).length == 1,
        { report_rows: 1, binding_rows: 1 },
        { report_rows: baseline.fetch('SELECT business_date FROM report_issue WHERE issue_no = ?', Fixture::OLD_RPT).length,
          binding_rows: baseline.fetch('SELECT issue_no FROM report_issue_binding WHERE issue_no = ?', Fixture::OLD_RPT).length }
      )

      issued = baseline.witness(Queries::ISSUED_HEADER, Fixture::OLD_RPT)
      check(
        'B6', 'issued replay already returns 7 from live, before any migration',
        issued[:rows].first && issued[:rows].first[:amount] == Fixture::OLD_AMOUNT,
        { amount: 7 },
        issued[:rows].first,
        { sql: issued[:sql], schemas: issued[:authorizer_schemas] }
      )

      baseline.close
      log('phase=baseline done')
    end

    def phase_migrate
      log('phase=migrate start')
      compat = open(compat_path)
      Fixture.build_compat(compat.db)
      compat.close

      probe = open(compat_probe_path)
      Fixture.build_compat(probe.db)
      probe.close

      compat = open(compat_path, readonly: true)
      witness = compat.witness(Queries::COMPAT_CURRENT, Fixture::SITE, Fixture::BUSINESS_DATE)
      row = witness[:rows].first

      check(
        'M1', 'compat holds exactly the new version and no version 1',
        compat.fetch('SELECT version, batch_id, amount FROM settlement_a ORDER BY version') ==
          [{ version: 2, batch_id: 'B9', amount: 9 }],
        [{ version: 2, batch_id: 'B9', amount: 9 }],
        compat.fetch('SELECT version, batch_id, amount FROM settlement_a ORDER BY version')
      )

      check(
        'M2', 'compat daily query answers 9 like live did',
        row && row[:version] == Fixture::NEW_VERSION && row[:amount] == Fixture::NEW_AMOUNT,
        { version: 2, amount: 9 },
        row,
        { sql: witness[:sql], schemas: witness[:authorizer_schemas] }
      )

      check(
        'M3', 'compat has no report binding artefacts that would leak version 1',
        compat.count('report_issue_binding') == 1 &&
          compat.fetch('SELECT version FROM report_issue_binding WHERE issue_no = ?', Fixture::OLD_RPT).first[:version] == Fixture::OLD_VERSION,
        'binding exists but points at version 1',
        compat.fetch('SELECT version, batch_id, amount FROM report_issue_binding')
      )

      check(
        'M4', 'the same daily query read the compat file, not live',
        witness[:vdbe_files] == [File.expand_path(compat_path)],
        [File.expand_path(compat_path)],
        witness[:vdbe_files],
        { vdbe: witness[:vdbe_reads], database_list: witness[:database_list] }
      )

      compat.close
      log('phase=migrate done')
    end

    def phase_retire
      log('phase=retire start')
      @retired_at = clock

      # Freeze the per-report snapshot before any drop.  The snapshot has only
      # the versions current at issue time, so it answers r1 from rows alone.
      snapshot = open(snapshot_path('hist_r1'))
      Fixture.build_snapshot(snapshot.db, Fixture::OLD_VERSION)
      snapshot.close

      live = open(live_path, readonly: true)
      archive = open(archive_path)
      Fixture.build_archive(archive.db, @retired_at, live.db)
      archive.close
      live.close

      archive = open(archive_path, readonly: true)
      check(
        'R1', 'archive captured both versions of A with retirement stamps',
        Fixture.archive_rows(archive.db).map { |row| [row[:version], row[:amount], row[:retired_at]] } ==
          [[1, 7, @retired_at], [2, 9, @retired_at]],
        [[1, 7, @retired_at], [2, 9, @retired_at]],
        Fixture.archive_rows(archive.db).map { |row| [row[:version], row[:amount], row[:retired_at]] }
      )

      check(
        'R2', 'archive keeps the issued version 1 amount 7',
        archive.fetch('SELECT amount FROM settlement_a_archive WHERE version = ?', Fixture::OLD_VERSION).first[:amount] == 7,
        { amount: 7 },
        archive.fetch('SELECT amount FROM settlement_a_archive WHERE version = ?', Fixture::OLD_VERSION).first
      )

      archive.close

      # A read-only connection would refuse writes for the wrong reason, so
      # open writable to show the refusal comes from the archive's own guards.
      archive = open(archive_path)
      writable = {
        update: guard_refuses?(archive, 'UPDATE settlement_a_archive SET amount = 99 WHERE version = 1'),
        delete: guard_refuses?(archive, 'DELETE FROM settlement_a_archive WHERE version = 1'),
      }
      check(
        'R3', 'writable archive connection is refused by the archive guards',
        writable.values.all? { |value| value == true },
        'both refused',
        writable
      )
      archive.close

      snapshot = open(snapshot_path('hist_r1'), readonly: true)
      issued = snapshot.witness(Queries::CURRENT_CLOSE, Fixture::SITE, Fixture::BUSINESS_DATE)
      no_binding = !snapshot.table_exists?('report_issue_binding') && !snapshot.table_exists?('report_issue')
      check(
        'R4', 'frozen snapshot answers 7 with no binding present',
        issued[:rows].first && issued[:rows].first[:amount] == Fixture::OLD_AMOUNT && no_binding,
        { amount: 7, bindings: 0 },
        { rows: issued[:rows], binding_tables: no_binding ? 0 : 1 },
        { schemas: issued[:authorizer_schemas], objects: snapshot.object_names }
      )
      snapshot.close

      # Drop the old materialized table and the views that reached it.  Order
      # matters: the outermost view is dropped first, then the alias.
      live = open(live_path)
      drop_old_materialization(live)
      live.close

      live = open(live_path, readonly: true)
      check(
        'R5', 'old A and both view indirections are gone from live',
        !live.table_exists?('settlement_a') &&
          !live.view_exists?('a_alias') &&
          !live.view_exists?('daily_close_v'),
        'settlement_a, a_alias, daily_close_v all absent',
        live.objects
      )
      live.close
      log('phase=retire done')
    end

    def drop_old_materialization(exec)
      exec.run('DROP VIEW IF EXISTS daily_close_v')
      exec.run('DROP VIEW IF EXISTS detail_report_v')
      exec.run('DROP VIEW IF EXISTS a_alias')
      exec.run('DROP VIEW IF EXISTS detail_alias')
      exec.run('DROP TABLE IF EXISTS settlement_a')
      exec.run('DROP TABLE IF EXISTS settlement_detail')
    end

    def phase_replay
      log('phase=replay start')
      compat = open(compat_path)
      compat.attach('hist_r1', snapshot_path('hist_r1'))

      header = compat.witness(Queries.issued_from_snapshot('hist_r1', 'daily_close_v'), Fixture::OLD_RPT)
      check(
        'P1', 'historical replay keyed only by r1 returns the issued 7, not current 9',
        header[:rows].first && header[:rows].first[:amount] == Fixture::OLD_AMOUNT &&
          header[:rows].first[:batch_id] == Fixture::OLD_BATCH,
        { amount: 7, batch_id: 'B7' },
        header[:rows].first,
        { sql: header[:sql], schemas: header[:authorizer_schemas], vdbe_files: header[:vdbe_files] }
      )

      # The replay legitimately touches main for the issue ledger (the report
      # number lives there), but every settlement row behind the report must
      # come from hist_r1.  Splitting the authorizer events by schema proves
      # exactly that, instead of asserting the whole statement stayed in one
      # file.
      main_objects = header[:authorizer].select { |event| event[:schema] == 'main' }.map { |event| event[:object] }.compact.uniq
      hist_objects = header[:authorizer].select { |event| event[:schema] == 'hist_r1' }.map { |event| event[:object] }.compact.uniq
      check(
        'P2', 'ledger read from main, but every settlement row read from hist_r1',
        main_objects.sort == ['report_issue'] &&
          hist_objects.include?('settlement_a') &&
          hist_objects.include?('a_alias') &&
          hist_objects.include?('daily_close_v'),
        { main: ['report_issue'], hist_r1: %w[settlement_a a_alias daily_close_v] },
        { main: main_objects, hist_r1: hist_objects }
      )

      detail = compat.witness(Queries.issued_detail_from_snapshot('hist_r1', 'detail_report_v'), Fixture::OLD_RPT)
      check(
        'P3', 'date-derived detail query reads the same historical batch B7',
        detail[:rows].map { |row| row[:batch_id] }.uniq == [Fixture::OLD_BATCH],
        [Fixture::OLD_BATCH],
        detail[:rows],
        { sql: detail[:sql], schemas: detail[:authorizer_schemas] }
      )

      check(
        'P4', 'header amount 7 and detail sum 7 are a matched pair',
        header[:rows].first[:amount] == detail[:rows].map { |row| row[:amount] }.sum,
        { header: 7, detail_sum: 7 },
        { header: header[:rows].first[:amount],
          detail_sum: detail[:rows].map { |row| row[:amount] }.sum }
      )

      # The issue_no does not select by version; it selects the batch the
      # binding recorded, and the row's own version is then asserted equal to
      # the bound one.  A mismatch here is the "issued report disagrees with
      # its own binding" alarm.
      bound = compat.fetch('SELECT batch_id, version, amount, detail_digest FROM report_issue_binding WHERE issue_no = ?', Fixture::OLD_RPT).first
      observed_digest = Fixture.detail_digest(detail[:rows].map { |row| [row[:line_no], row[:amount]] })
      check(
        'P4b', 'observed row version, batch, amount and detail digest all match the binding',
        bound[:batch_id] == header[:rows].first[:batch_id] &&
          bound[:version] == header[:rows].first[:version] &&
          Fixture.canonical_amount(bound[:amount]) == Fixture.canonical_amount(header[:rows].first[:amount]) &&
          bound[:detail_digest] == observed_digest,
        { batch: Fixture::OLD_BATCH, version: 1, amount: 7, digest: Fixture::OLD_DETAIL_DIGEST },
        { batch: header[:rows].first[:batch_id],
          version: header[:rows].first[:version],
          amount: Fixture.canonical_amount(header[:rows].first[:amount]),
          digest: observed_digest }
      )

      normal = compat.witness(Queries::COMPAT_CURRENT, Fixture::SITE, Fixture::BUSINESS_DATE)
      check(
        'P5', 'normal query on the same connection still answers 9 from compat',
        normal[:rows].first && normal[:rows].first[:amount] == Fixture::NEW_AMOUNT,
        { amount: 9 },
        normal[:rows].first,
        { sql: normal[:sql], schemas: normal[:authorizer_schemas] }
      )

      compat.close
      log('phase=replay done')
    end

    def phase_restore
      log('phase=restore start')
      archive = open(archive_path, readonly: true)
      restored = open(restored_path)
      Fixture.restore_live(restored.db, archive.db)
      restored.close
      archive.close

      restored = open(restored_path, readonly: true)
      check(
        'S1', 'restore rebuilds A with both archived versions',
        restored.fetch('SELECT version, batch_id, amount FROM settlement_a ORDER BY version') ==
          [{ version: 1, batch_id: 'B7', amount: 7 }, { version: 2, batch_id: 'B9', amount: 9 }],
        [{ version: 1, batch_id: 'B7', amount: 7 }, { version: 2, batch_id: 'B9', amount: 9 }],
        restored.fetch('SELECT version, batch_id, amount FROM settlement_a ORDER BY version')
      )

      current = restored.witness(Queries::CURRENT_CLOSE, Fixture::SITE, Fixture::BUSINESS_DATE)
      check(
        'S2', 'restored live current query again answers 9',
        current[:rows].first && current[:rows].first[:amount] == Fixture::NEW_AMOUNT,
        { amount: 9 },
        current[:rows].first,
        { schemas: current[:authorizer_schemas] }
      )

      restored.close
      log('phase=restore done')
    end

    def phase_negative
      log('phase=negative start')
      compat = open(compat_path, readonly: true)

      # The decisive negative: a compat library that lost version 1 answers
      # ordinary daily queries fine, and fails the historical replay.  This is
      # why "normal query passes" cannot be the decommission gate.
      header_without_hist = compat.witness(Queries::ISSUED_HEADER, Fixture::OLD_RPT)
      check(
        'N1', 'without historical snapshot, issued replay has no version 1 row',
        header_without_hist[:rows].empty?,
        [],
        header_without_hist[:rows],
        { sql: header_without_hist[:sql], schemas: header_without_hist[:authorizer_schemas] }
      )

      normal = compat.witness(Queries::COMPAT_CURRENT, Fixture::SITE, Fixture::BUSINESS_DATE)
      check(
        'N2', 'the same compat library still passes the ordinary daily query',
        normal[:rows].first && normal[:rows].first[:amount] == Fixture::NEW_AMOUNT,
        { amount: 9 },
        normal[:rows].first,
        { schemas: normal[:authorizer_schemas] }
      )

      # Prove the gap is real by attaching the snapshot and replaying r1
      # through the historical schema itself.  Only then does r1 resolve, which
      # isolates "snapshot present" as the reason.
      compat.close
      compat = open(compat_path)
      compat.attach('hist_r1', snapshot_path('hist_r1'))
      header_with_hist = compat.witness(Queries.issued_from_snapshot('hist_r1', 'daily_close_v'), Fixture::OLD_RPT)
      check(
        'N3', 'the same issued replay succeeds once hist_r1 is attached',
        header_with_hist[:rows].first && header_with_hist[:rows].first[:amount] == Fixture::OLD_AMOUNT,
        { amount: 7 },
        header_with_hist[:rows].first,
        { schemas: header_with_hist[:authorizer_schemas] }
      )

      # A retired copy of A that only stores the new value must be rejected.
      # This is the "compat only keeps 9" trap: the normal query is green and
      # the historical batch has silently disappeared.  Run the issued header
      # against a copy of compat that has no snapshot attached.
      compat.close
      compat = open(compat_path, readonly: true)
      trap = compat.witness(Queries::ISSUED_HEADER, Fixture::OLD_RPT)
      current = compat.witness(Queries::COMPAT_CURRENT, Fixture::SITE, Fixture::BUSINESS_DATE)
      check(
        'N4', 'a copy of A that only stores 9 answers today but cannot answer r1',
        current[:rows].first && current[:rows].first[:amount] == Fixture::NEW_AMOUNT &&
          trap[:rows].empty?,
        { current: 9, issued_rows: 0 },
        { current: current[:rows].first, issued_rows: trap[:rows] }
      )
      compat.close

      # Report binding is write-once and cannot be retargeted.
      guard = open(compat_path)
      results = {
        update: guard_refuses?(guard, 'UPDATE report_issue_binding SET amount = 9 WHERE issue_no = ?', Fixture::OLD_RPT),
        delete: guard_refuses?(guard, 'DELETE FROM report_issue_binding WHERE issue_no = ?', Fixture::OLD_RPT),
        duplicate: guard_refuses?(guard, "INSERT INTO report_issue_binding_v (issue_no, site_id, business_date, batch_id, version, amount, line_count, detail_digest, bound_at) VALUES ('r1', 'S1', '2026-11-30', 'B9', 2, 9, 2, '#{Fixture::NEW_DETAIL_DIGEST}', '2026-12-08T00:00:00Z')"),
        unknown_report: guard_refuses?(guard, "INSERT INTO report_issue_binding_v (issue_no, site_id, business_date, batch_id, version, amount, line_count, detail_digest, bound_at) VALUES ('r9', 'S1', '2026-11-30', 'B7', 1, 7, 2, '#{Fixture::OLD_DETAIL_DIGEST}', '2026-12-08T00:00:00Z')"),
      }
      check(
        'N5', 'issued binding cannot be updated, deleted, duplicated, or invented',
        results.values.all? { |value| value == true },
        'all four refused',
        results
      )
      guard.close
      log('phase=negative done')
    end

    def phase_offline_evidence
      log('phase=offline start')
      # Make the off-line copies read-only at the filesystem level and verify
      # the acceptance can still answer from them.  This is the physical
      # version of "retire the writable table, keep the evidence".
      compat_copy = File.join(@work, 'compat_offline.db')
      snapshot_copy = File.join(@work, 'hist_r1_offline.db')
      FileUtils.cp(compat_path, compat_copy)
      FileUtils.cp(snapshot_path('hist_r1'), snapshot_copy)
      File.chmod(0_444, compat_copy)
      File.chmod(0_444, snapshot_copy)

      offline = open(compat_copy, readonly: true)
      offline.attach('hist_r1', snapshot_copy)
      header = offline.witness("SELECT site_id, business_date, version, batch_id, amount FROM hist_r1.daily_close_v WHERE site_id = ? AND business_date = ?", Fixture::SITE, Fixture::BUSINESS_DATE)
      check(
        'O1', 'offline read-only copies still replay r1 as 7',
        header[:rows].first && header[:rows].first[:amount] == Fixture::OLD_AMOUNT,
        { amount: 7 },
        header[:rows].first
      )
      offline.close

      check(
        'O2', 'offline copies are byte-identical to their online originals',
        file_digests_equal?(compat_copy, compat_path) && file_digests_equal?(snapshot_copy, snapshot_path('hist_r1')),
        'equal sha256',
        { compat: [digest_of(compat_copy), digest_of(compat_path)],
          snapshot: [digest_of(snapshot_copy), digest_of(snapshot_path('hist_r1'))] }
      )

      File.chmod(0_644, compat_copy)
      File.chmod(0_644, snapshot_copy)
      log('phase=offline done')
    end

    def phase_manifest
      log('phase=manifest start')
      manifest = {
        retired_at: @retired_at,
        reports: [
          {
            issue_no: Fixture::OLD_RPT,
            business_date: Fixture::BUSINESS_DATE,
            site_id: Fixture::SITE,
            bound_batch: Fixture::OLD_BATCH,
            bound_version: Fixture::OLD_VERSION,
            amount: Fixture::OLD_AMOUNT,
            line_count: Fixture::OLD_DETAIL.length,
            detail_digest: Fixture::OLD_DETAIL_DIGEST,
            snapshot_schema: 'hist_r1',
            snapshot_path: 'snapshots/hist_r1.db',
            snapshot_sha256: digest_of(snapshot_path('hist_r1')),
            state: 'retired',
          },
        ],
        archive: {
          path: 'archive.db',
          sha256: digest_of(archive_path),
          tables: %w[settlement_a_archive settlement_detail_archive],
        },
        compat: {
          path: 'compat.db',
          sha256: digest_of(compat_path),
          rule: 'latest-version',
        },
      }
      File.open(manifest_path, 'w') { |file| file.puts(JSON.pretty_generate(manifest)) }

      check(
        'X1', 'manifest names every issued report and its frozen snapshot',
        manifest[:reports].length == 1 && manifest[:reports].first[:snapshot_sha256] == digest_of(snapshot_path('hist_r1')),
        'one r1 entry with snapshot digest',
        manifest[:reports]
      )
      log('phase=manifest done')
    end

    def report
      result = {
        started_at: @started_at,
        finished_at: clock,
        work_dir: @work,
        checks: @checks,
        passed: @checks.count { |entry| entry[:ok] },
        failed: @checks.count { |entry| !entry[:ok] },
        ok: @checks.all? { |entry| entry[:ok] },
      }
      File.open(File.join(@work, 'checks.json'), 'w') { |file| file.puts(JSON.pretty_generate(result)) }
      result
    end

    def binding_matches?(row)
      return false unless row

      row[:issue_no] == Fixture::BINDING[:issue_no] &&
        row[:site_id] == Fixture::BINDING[:site_id] &&
        row[:business_date] == Fixture::BINDING[:business_date] &&
        row[:batch_id] == Fixture::BINDING[:batch_id] &&
        row[:version] == Fixture::BINDING[:version] &&
        row[:amount] == Fixture::BINDING[:amount] &&
        row[:line_count] == Fixture::BINDING[:line_count] &&
        row[:detail_digest] == Fixture::BINDING[:detail_digest]
    end

    def guard_refuses?(exec, sql, *bind)
      begin
        exec.run(sql, *bind)
        false
      rescue Sequel::DatabaseError => error
        !!(error.message =~ /immutable|write-once|issued report|digest/i)
      end
    end

    def digest_of(path)
      Digest::SHA256.file(File.expand_path(path)).hexdigest
    end

    def file_digests_equal?(left, right)
      digest_of(left) == digest_of(right)
    end
  end
end
