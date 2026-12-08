# frozen-string-literal: true

# The queries the acceptance report uses.  Each one is a datum the question
# asks about, not a free-form exploration:
#
#   * current_close  - what today's site rule sees through the same-name view
#   * issued_header  - the issued report's header, resolved through the chain
#   * issued_detail  - the issued report's line set, same historical batch
#   * date_detail    - a detail query derived only from an old business date
#   * pairing        - header amount vs detail sum for one batch
#
# The issued queries deliberately do NOT read a version column from
# report_issue_binding to choose rows.  They pick the row by the batch the
# binding recorded and then compare what was observed with what is bound,
# because an issued report carries only (business_date, issue_no) and the
# version is an assertion to check, not an input to trust.
module Acceptance
  module Queries
    CURRENT_CLOSE = <<~SQL
      SELECT site_id, business_date, version, batch_id, amount, line_count
      FROM daily_close_v
      WHERE site_id = ? AND business_date = ?
    SQL

    # Header replay: resolve r1 by its issue_no and the business date it was
    # issued for, then read the batch the binding pinned.  The row's amount is
    # compared to the bound amount; the row's version is not used to find the
    # row.
    ISSUED_HEADER = <<~SQL
      SELECT h.site_id, h.business_date, h.version, h.batch_id,
             h.amount, h.line_count,
             b.amount AS bound_amount, b.version AS bound_version,
             b.batch_id AS bound_batch, b.detail_digest
      FROM report_issue r
      JOIN report_issue_binding b
        ON b.issue_no = r.issue_no
       AND b.business_date = r.business_date
      JOIN a_alias h
        ON h.site_id = b.site_id
       AND h.business_date = b.business_date
       AND h.batch_id = b.batch_id
      WHERE r.issue_no = ?
    SQL

    # Detail replay: the same historical batch as the header, reached through
    # detail_alias rather than a version predicate.  This is the second result
    # set the question says must be checked as a matched pair with the header.
    ISSUED_DETAIL = <<~SQL
      SELECT r.issue_no, d.batch_id, d.version, d.line_no, d.amount
      FROM report_issue r
      JOIN report_issue_binding b
        ON b.issue_no = r.issue_no
       AND b.business_date = r.business_date
      JOIN detail_alias d
        ON d.site_id = b.site_id
       AND d.business_date = b.business_date
       AND d.batch_id = b.batch_id
      WHERE r.issue_no = ?
      ORDER BY d.line_no
    SQL

    # The issued-with-replay shape the question actually asks for: the only
    # key is issue_no, which supplies the business date; the historical view
    # then picks its own row set.  No version and no batch is an input.
    def self.issued_from_snapshot(schema, view)
      <<~SQL
        SELECT h.site_id, h.business_date, h.version, h.batch_id,
               h.amount, h.line_count
        FROM report_issue r
        JOIN #{schema}.#{view} h
          ON h.business_date = r.business_date
        WHERE r.issue_no = ?
      SQL
    end

    def self.issued_detail_from_snapshot(schema, view)
      <<~SQL
        SELECT r.issue_no, d.batch_id, d.version, d.line_no, d.amount
        FROM report_issue r
        JOIN #{schema}.#{view} d
          ON d.business_date = r.business_date
        WHERE r.issue_no = ?
        ORDER BY d.line_no
      SQL
    end

    # The "other query derived from an old business date" the question
    # mentions.  It names no issue_no and no batch; it only takes the old date.
    # In the compat library this must still see the historical batch.
    DATE_DETAIL = <<~SQL
      SELECT batch_id, version, line_no, amount
      FROM detail_alias
      WHERE site_id = ? AND business_date = ?
      ORDER BY line_no
    SQL

    PAIRING = <<~SQL
      SELECT b.batch_id, b.amount AS bound_amount,
             COUNT(d.line_no) AS lines,
             COALESCE(SUM(d.amount), 0) AS detail_sum
      FROM report_issue_binding b
      LEFT JOIN detail_alias d
        ON d.site_id = b.site_id
       AND d.business_date = b.business_date
       AND d.batch_id = b.batch_id
      WHERE b.issue_no = ?
      GROUP BY b.batch_id, b.amount
    SQL

    # The compat-library probe: a normal daily query that has no issue_no.
    # Passing this proves the compat database answers today's business.  It
    # says nothing about the issued report, which is the whole point of the
    # last acceptance check.
    COMPAT_CURRENT = <<~SQL
      SELECT site_id, business_date, version, batch_id, amount, line_count
      FROM daily_close_v
      WHERE site_id = ? AND business_date = ?
    SQL

    # What a normal query actually read.  It is run in the same connection as
    # COMPAT_CURRENT so the physical file and schema are the ones the query
    # used, not ones inferred from the connection string.
    PROVENANCE = <<~SQL
      SELECT (SELECT file FROM pragma_database_list WHERE name = 'main') AS main_file,
             (SELECT file FROM pragma_database_list WHERE name = 'compat') AS compat_file
    SQL
  end
end
