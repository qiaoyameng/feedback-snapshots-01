# frozen-string-literal: true

# The fixture is the situation in the question written down as data:
#
# * site S1 closed 2026-11-30 twice.  Version 1 is batch B7 with 7, version 2
#   is batch B9 with 9.  Old materialized table A still holds both versions
#   and is only reachable through the alias view a_alias.
# * report r1 was issued while version 1 was current.  The issued artefact is
#   only (issue_no, business_date); it carries no version and no batch.  What
#   the old reader actually saw is pinned in report_issue_binding at issue time.
# * today's site rule picks the latest version, so the current view chain
#   daily_close_v -> a_alias -> settlement_a reads 9.
# * compat keeps only the new value (B9/9) and has no version 1 row at all.
require 'digest'
require 'bigdecimal'

module Acceptance
  module Fixture
    SITE = 'S1'
    BUSINESS_DATE = '2026-11-30'
    OLD_RPT = 'r1'
    OLD_BATCH = 'B7'
    OLD_VERSION = 1
    OLD_AMOUNT = 7
    NEW_BATCH = 'B9'
    NEW_VERSION = 2
    NEW_AMOUNT = 9
    OLD_ISSUED_AT = '2026-11-30T01:00:00Z'
    NEW_ISSUED_AT = '2026-11-30T02:00:00Z'

    OLD_DETAIL = [[1, 3], [2, 4]].freeze
    NEW_DETAIL = [[1, 4], [2, 5]].freeze

    # SQLite returns NUMERIC columns as BigDecimal, so the digest has to be
    # computed over a canonical decimal text, not over Ruby's inspection form.
    def self.canonical_amount(value)
      BigDecimal(value.to_s).to_s('F')
    end

    def self.detail_digest(lines)
      Digest::SHA256.hexdigest(
        lines.map { |line_no, amount| "#{line_no}:#{canonical_amount(amount)}" }.join('|')
      )
    end

    OLD_DETAIL_DIGEST = detail_digest(OLD_DETAIL)
    NEW_DETAIL_DIGEST = detail_digest(NEW_DETAIL)

    SITE_RULE = <<~SQL
      CREATE TABLE site_rule (
        site_id TEXT NOT NULL PRIMARY KEY,
        rule_code TEXT NOT NULL
      )
    SQL

    SETTLEMENT_A = <<~SQL
      CREATE TABLE settlement_a (
        site_id TEXT NOT NULL,
        business_date TEXT NOT NULL,
        version INTEGER NOT NULL,
        batch_id TEXT NOT NULL,
        amount NUMERIC NOT NULL,
        line_count INTEGER NOT NULL,
        issued_at TEXT NOT NULL,
        PRIMARY KEY (site_id, business_date, version),
        UNIQUE (site_id, business_date, batch_id)
      )
    SQL

    SETTLEMENT_DETAIL = <<~SQL
      CREATE TABLE settlement_detail (
        site_id TEXT NOT NULL,
        business_date TEXT NOT NULL,
        version INTEGER NOT NULL,
        batch_id TEXT NOT NULL,
        line_no INTEGER NOT NULL,
        amount NUMERIC NOT NULL,
        PRIMARY KEY (site_id, business_date, version, line_no)
      )
    SQL

    REPORT_ISSUE = <<~SQL
      CREATE TABLE report_issue (
        issue_no TEXT NOT NULL PRIMARY KEY,
        business_date TEXT NOT NULL
      )
    SQL

    REPORT_ISSUE_BINDING = <<~SQL
      CREATE TABLE report_issue_binding (
        issue_no TEXT NOT NULL PRIMARY KEY,
        site_id TEXT NOT NULL,
        business_date TEXT NOT NULL,
        batch_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        amount NUMERIC NOT NULL,
        line_count INTEGER NOT NULL,
        detail_digest TEXT NOT NULL,
        bound_at TEXT NOT NULL,
        FOREIGN KEY (issue_no) REFERENCES report_issue (issue_no)
      )
    SQL

    A_ALIAS = 'CREATE VIEW a_alias AS SELECT * FROM settlement_a'
    DETAIL_ALIAS = 'CREATE VIEW detail_alias AS SELECT * FROM settlement_detail'

    DAILY_CLOSE_VIEW = <<~SQL
      CREATE VIEW daily_close_v AS
      SELECT a.site_id, a.business_date, a.version, a.batch_id,
             a.amount, a.line_count
      FROM a_alias AS a
      JOIN site_rule AS r
        ON r.site_id = a.site_id
      WHERE r.rule_code = 'LATEST_VERSION'
        AND a.version = (SELECT MAX(x.version)
                         FROM a_alias AS x
                         WHERE x.site_id = a.site_id
                           AND x.business_date = a.business_date)
    SQL

    DETAIL_VIEW = <<~SQL
      CREATE VIEW detail_report_v AS
      SELECT d.site_id, d.business_date, d.version, d.batch_id,
             d.line_no, d.amount
      FROM detail_alias AS d
      JOIN a_alias AS a
        ON a.site_id = d.site_id
       AND a.business_date = d.business_date
       AND a.batch_id = d.batch_id
      JOIN site_rule AS r
        ON r.site_id = d.site_id
      WHERE r.rule_code = 'LATEST_VERSION'
        AND a.version = (SELECT MAX(x.version)
                         FROM a_alias AS x
                         WHERE x.site_id = a.site_id
                           AND x.business_date = a.business_date)
    SQL

    # The binding is the write-once record of what the old reader saw.  It is
    # written through a guard view so that an issued report cannot be bound
    # twice, cannot be bound to a business date it was not issued for, and
    # cannot be bound without a detail digest.  Updates and deletes on the
    # underlying table are refused as well.
    BINDING_GUARD = <<~SQL
      CREATE VIEW report_issue_binding_v AS
      SELECT * FROM report_issue_binding;

      CREATE TRIGGER report_issue_binding_v_ins
      INSTEAD OF INSERT ON report_issue_binding_v
      BEGIN
        SELECT RAISE(ABORT, 'binding must be for an issued report')
        WHERE NOT EXISTS (
          SELECT 1 FROM report_issue
          WHERE issue_no = NEW.issue_no
            AND business_date = NEW.business_date
        );
        SELECT RAISE(ABORT, 'binding is write-once')
        WHERE EXISTS (
          SELECT 1 FROM report_issue_binding
          WHERE issue_no = NEW.issue_no
        );
        SELECT RAISE(ABORT, 'binding must carry a 64-character detail digest')
        WHERE length(NEW.detail_digest) <> 64;
        INSERT INTO report_issue_binding
          (issue_no, site_id, business_date, batch_id, version,
           amount, line_count, detail_digest, bound_at)
        VALUES
          (NEW.issue_no, NEW.site_id, NEW.business_date, NEW.batch_id,
           NEW.version, NEW.amount, NEW.line_count, NEW.detail_digest,
           NEW.bound_at);
      END;

      CREATE TRIGGER report_issue_binding_no_update
      BEFORE UPDATE ON report_issue_binding
      BEGIN
        SELECT RAISE(ABORT, 'binding is write-once');
      END;

      CREATE TRIGGER report_issue_binding_no_delete
      BEFORE DELETE ON report_issue_binding
      BEGIN
        SELECT RAISE(ABORT, 'binding is write-once');
      END;
    SQL

    ROWS = [
      { site_id: SITE, business_date: BUSINESS_DATE, version: OLD_VERSION,
        batch_id: OLD_BATCH, amount: OLD_AMOUNT, line_count: OLD_DETAIL.length,
        issued_at: OLD_ISSUED_AT },
      { site_id: SITE, business_date: BUSINESS_DATE, version: NEW_VERSION,
        batch_id: NEW_BATCH, amount: NEW_AMOUNT, line_count: NEW_DETAIL.length,
        issued_at: NEW_ISSUED_AT },
    ].freeze

    DETAIL_ROWS = [
      { site_id: SITE, business_date: BUSINESS_DATE, version: OLD_VERSION,
        batch_id: OLD_BATCH, line_no: OLD_DETAIL[0][0], amount: OLD_DETAIL[0][1] },
      { site_id: SITE, business_date: BUSINESS_DATE, version: OLD_VERSION,
        batch_id: OLD_BATCH, line_no: OLD_DETAIL[1][0], amount: OLD_DETAIL[1][1] },
      { site_id: SITE, business_date: BUSINESS_DATE, version: NEW_VERSION,
        batch_id: NEW_BATCH, line_no: NEW_DETAIL[0][0], amount: NEW_DETAIL[0][1] },
      { site_id: SITE, business_date: BUSINESS_DATE, version: NEW_VERSION,
        batch_id: NEW_BATCH, line_no: NEW_DETAIL[1][0], amount: NEW_DETAIL[1][1] },
    ].freeze

    BINDING = {
      issue_no: OLD_RPT,
      site_id: SITE,
      business_date: BUSINESS_DATE,
      batch_id: OLD_BATCH,
      version: OLD_VERSION,
      amount: OLD_AMOUNT,
      line_count: OLD_DETAIL.length,
      detail_digest: OLD_DETAIL_DIGEST,
      bound_at: OLD_ISSUED_AT,
    }.freeze

    ARCHIVE_A = <<~SQL
      CREATE TABLE settlement_a_archive (
        site_id TEXT NOT NULL,
        business_date TEXT NOT NULL,
        version INTEGER NOT NULL,
        batch_id TEXT NOT NULL,
        amount NUMERIC NOT NULL,
        line_count INTEGER NOT NULL,
        issued_at TEXT NOT NULL,
        retired_at TEXT NOT NULL,
        retired_reason TEXT NOT NULL,
        PRIMARY KEY (site_id, business_date, version)
      )
    SQL

    ARCHIVE_DETAIL = <<~SQL
      CREATE TABLE settlement_detail_archive (
        site_id TEXT NOT NULL,
        business_date TEXT NOT NULL,
        version INTEGER NOT NULL,
        batch_id TEXT NOT NULL,
        line_no INTEGER NOT NULL,
        amount NUMERIC NOT NULL,
        retired_at TEXT NOT NULL,
        PRIMARY KEY (site_id, business_date, version, line_no)
      )
    SQL

    MANIFEST = <<~SQL
      CREATE TABLE retirement_manifest (
        issue_no TEXT NOT NULL PRIMARY KEY,
        business_date TEXT NOT NULL,
        site_id TEXT NOT NULL,
        bound_batch TEXT NOT NULL,
        bound_version INTEGER NOT NULL,
        amount NUMERIC NOT NULL,
        line_count INTEGER NOT NULL,
        detail_digest TEXT NOT NULL,
        snapshot_schema TEXT NOT NULL,
        snapshot_path TEXT NOT NULL,
        snapshot_sha256 TEXT NOT NULL,
        retired_at TEXT NOT NULL,
        state TEXT NOT NULL
      )
    SQL

    ARCHIVE_GUARDS = <<~SQL
      CREATE TRIGGER settlement_a_archive_no_update
      BEFORE UPDATE ON settlement_a_archive
      BEGIN
        SELECT RAISE(ABORT, 'archive is immutable');
      END;

      CREATE TRIGGER settlement_a_archive_no_delete
      BEFORE DELETE ON settlement_a_archive
      BEGIN
        SELECT RAISE(ABORT, 'archive is immutable');
      END;

      CREATE TRIGGER settlement_detail_archive_no_update
      BEFORE UPDATE ON settlement_detail_archive
      BEGIN
        SELECT RAISE(ABORT, 'archive is immutable');
      END;

      CREATE TRIGGER settlement_detail_archive_no_delete
      BEFORE DELETE ON settlement_detail_archive
      BEGIN
        SELECT RAISE(ABORT, 'archive is immutable');
      END;
    SQL

    def self.build_ledger(db)
      db.run REPORT_ISSUE
      db[:report_issue].insert(issue_no: OLD_RPT, business_date: BUSINESS_DATE)
      db.run REPORT_ISSUE_BINDING
      db.run BINDING_GUARD
      db.run <<~SQL
        INSERT INTO report_issue_binding_v
          (issue_no, site_id, business_date, batch_id, version,
           amount, line_count, detail_digest, bound_at)
        VALUES
          ('#{OLD_RPT}', '#{SITE}', '#{BUSINESS_DATE}', '#{OLD_BATCH}',
           #{OLD_VERSION}, #{OLD_AMOUNT}, #{OLD_DETAIL.length},
           '#{OLD_DETAIL_DIGEST}', '#{OLD_ISSUED_AT}')
      SQL
    end

    def self.build_view_chain(db)
      db.run A_ALIAS
      db.run DETAIL_ALIAS
      db.run DAILY_CLOSE_VIEW
      db.run DETAIL_VIEW
    end

    # The legacy live library: A with both versions, the alias chain, the
    # current rule, and the issue ledger.
    def self.build_live(db)
      db.run SITE_RULE
      db[:site_rule].insert(site_id: SITE, rule_code: 'LATEST_VERSION')
      db.run SETTLEMENT_A
      db[:settlement_a].multi_insert(ROWS)
      db.run SETTLEMENT_DETAIL
      db[:settlement_detail].multi_insert(DETAIL_ROWS)
      build_view_chain(db)
      build_ledger(db)
    end

    # The compat library: only what is current now.  There is no version 1
    # row and no alias that could reach one.
    def self.build_compat(db)
      db.run SITE_RULE
      db[:site_rule].insert(site_id: SITE, rule_code: 'LATEST_VERSION')
      db.run SETTLEMENT_A
      db[:settlement_a].insert(ROWS.last)
      db.run SETTLEMENT_DETAIL
      db[:settlement_detail].multi_insert(DETAIL_ROWS.last(2))
      build_view_chain(db)
      build_ledger(db)
    end

    # The frozen per-report snapshot: the same view chain and the same site
    # rule, but only the versions that were current when the report was
    # issued.  Deliberately no report_issue and no binding, so a replay can
    # never lean on the pin to choose a row.  The row set alone must answer
    # the issued report.
    def self.build_snapshot(db, version = OLD_VERSION)
      rows = ROWS.select { |row| row[:version] == version }
      details = DETAIL_ROWS.select { |row| row[:version] == version }
      db.run SITE_RULE
      db[:site_rule].insert(site_id: SITE, rule_code: 'LATEST_VERSION')
      db.run SETTLEMENT_A
      db[:settlement_a].multi_insert(rows)
      db.run SETTLEMENT_DETAIL
      db[:settlement_detail].multi_insert(details)
      build_view_chain(db)
    end

    def self.build_archive(db, retired_at, source_db)
      db.run ARCHIVE_A
      archive_rows = source_db[:settlement_a].order(:version).all
      db[:settlement_a_archive].multi_insert(
        archive_rows.map { |row| row.merge(retired_at: retired_at, retired_reason: 'superseded') }
      )
      db.run ARCHIVE_DETAIL
      db[:settlement_detail_archive].multi_insert(
        source_db[:settlement_detail].order(:version, :line_no).all.map { |row| row.merge(retired_at: retired_at) }
      )
      db.run ARCHIVE_GUARDS
      db.run MANIFEST
    end

    def self.archive_rows(db)
      db[:settlement_a_archive].order(:version).all
    end

    def self.archive_detail_rows(db)
      db[:settlement_detail_archive].order(:version, :line_no).all
    end

    # Restore live from the archive: A with the archived versions, the same
    # alias chain and current rule, and the ledger from the surviving library.
    def self.restore_live(db, archive)
      db.run SITE_RULE
      db[:site_rule].insert(site_id: SITE, rule_code: 'LATEST_VERSION')
      db.run SETTLEMENT_A
      db[:settlement_a].multi_insert(
        archive_rows(archive).map { |row| row.reject { |key, _| %i[retired_at retired_reason].include?(key) } }
      )
      db.run SETTLEMENT_DETAIL
      db[:settlement_detail].multi_insert(
        archive_detail_rows(archive).map { |row| row.reject { |key, _| key == :retired_at } }
      )
      build_view_chain(db)
    end
  end
end
