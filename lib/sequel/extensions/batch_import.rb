# frozen-string-literal: true
#
# The batch_import extension adds Dataset#batch_import, a replay-friendly
# front end for inserting an array of hashes.
#
# Unlike Dataset#multi_insert, each hash keeps exactly the columns it
# contains.  A row that omits a column uses the database default, while a
# row that explicitly provides a NULL value clears it.  Rows are grouped
# into contiguous runs with the same column set, and each run is sent
# through Sequel's normal multi-row INSERT path in source order.
#
# When the dataset supports RETURNING, receipts are the rows returned by
# the database, so the actual primary key, revision, and trigger-assigned
# values are used.  If the database assigns values in AFTER INSERT
# triggers, receipts are refreshed by primary key.  Without RETURNING,
# each row is inserted separately so the actual primary key from that
# insert is used.  Receipts are never derived from the first primary key
# plus a position within the batch.
#
# A failed run is retried row by row.  The failing source row gets its own
# database error, and rows confirmed before it remain committed.  This
# keeps a later row from borrowing the primary key or sequence number that
# belongs to an earlier row.
#
# To load the extension into a single dataset:
#
#   ds = DB[:items].extension(:batch_import)
#
# To load it into all datasets for a database:
#
#   DB.extension(:batch_import)
#
# Related module: Sequel::BatchImport

#
module Sequel
  module BatchImport
    # Insert the given hashes, returning receipts in source order.
    #
    # Options:
    # :batch_size :: Maximum rows in one contiguous run.  Defaults to the
    #                database's import slice.
    # :match_columns :: In replay mode, columns identifying an existing
    #                   row.  Defaults to :source_row.
    # :mode :: Set to :replay to look up existing rows by :match_columns
    #          instead of inserting new rows.
    # :on_error :: :raise (default) or :collect.  With :collect, a failed
    #              source row is a hash with :source_index, :error, and
    #              :sql.  Successful rows are receipts with :source_index.
    # :primary_key :: Column used to refresh receipts by primary key.
    #                 Defaults to the table's single primary key column.
    # :returning :: Columns requested from RETURNING.  Defaults to the
    #               dataset's RETURNING values, or <tt>RETURNING *</tt>.
    # :revision_column :: In replay mode, only update when the source value
    #                     is greater than the stored value.  Defaults to
    #                     :revision.
    # :slice :: Alias for :batch_size.
    def batch_import(hashes, opts=OPTS)
      return [] if hashes.empty?

      rows = hashes.map{|h| h.to_h}
      batch_size = opts.fetch(:batch_size, opts.fetch(:slice, default_import_slice))
      returning = opts.fetch(:returning) { @opts[:returning] }
      primary_key_column = opts[:primary_key] || _batch_import_primary_key
      collect_errors = opts[:on_error] == :collect
      results = []
      if opts[:mode] == :replay
        _batch_import_replay(rows, opts, results)
      else
        _batch_import_runs(rows, batch_size).each do |run|
          _batch_import_run(run, returning, primary_key_column, collect_errors, results, opts)
        end
      end
      results
    end

    private

    # Return [columns, values, source_indexes] for each contiguous run of
    # rows with the same column set.
    def _batch_import_runs(rows, batch_size)
      runs = []
      current = nil

      rows.each_with_index do |row, index|
        columns = row.keys
        values = columns.map{|c| row[c]}

        if current && current[0] == columns && (batch_size.nil? || current[1].length < batch_size)
          current[1] << values
          current[2] << index
        else
          current = [columns, [values], [index]]
          runs << current
        end
      end

      runs
    end

    # Insert one run.  A multi-row INSERT is atomic, so if it fails it can
    # safely be retried row by row to isolate the failing source row.
    def _batch_import_run(run, returning, primary_key_column, collect_errors, results, opts)
      columns, values, indexes = run

      if supports_returning?(:insert)
        stmts = multi_insert_sql(columns, values)
        if stmts.length == 1
          begin
            sql = _batch_import_returning_sql(stmts.first, returning)
            rows = returning_fetch_rows(sql)
            rows.each_with_index do |receipt, i|
              _batch_import_store_receipt(receipt, indexes[i], primary_key_column, results)
            end
          rescue Sequel::DatabaseError
            # The single statement is atomic, so nothing from this run was
            # stored.  Retry each row so confirmed rows before the failing
            # row can still commit.
            _batch_import_run_rows(columns, values, indexes, returning, primary_key_column, results, collect_errors)
          end
        else
          # Adapter emits one INSERT per row.  Insert them one at a time so
          # a later failure cannot erase an earlier confirmed row.
          _batch_import_run_rows(columns, values, indexes, returning, primary_key_column, results, collect_errors)
        end
      else
        _batch_import_run_rows(columns, values, indexes, returning, primary_key_column, results, collect_errors)
      end
    end

    # Insert each row separately, collecting or raising per-row failures.
    def _batch_import_run_rows(columns, values, indexes, returning, primary_key_column, results, collect_errors)
      values.each_with_index do |v, i|
        begin
          _batch_import_insert_row(columns, v, indexes[i], returning, primary_key_column, results)
        rescue Sequel::DatabaseError => e
          if collect_errors
            results << {:source_index=>indexes[i], :error=>e, :sql=>insert_sql(columns, v)}
          else
            raise
          end
        end
      end
    end

    # Insert a single row and append its actual receipt.  With RETURNING,
    # use the returned hash; otherwise use the adapter's actual insert value.
    def _batch_import_insert_row(columns, values, index, returning, primary_key_column, results)
      if supports_returning?(:insert)
        insert_ds = if returning.nil? || returning == [true] || returning.empty?
          self.returning
        else
          self.returning(*returning)
        end
        receipt = insert_ds.insert(columns, values)
        if receipt.is_a?(Array)
          receipt = receipt.first || {}
        elsif !receipt.is_a?(Hash)
          receipt = {}
        end
      else
        pk = insert(columns, values)
        receipt = {:primary_key=>pk}
        receipt[primary_key_column] = pk if primary_key_column
      end
      _batch_import_store_receipt(receipt, index, primary_key_column, results)
    end

    # Store a receipt.  Refresh by primary key so AFTER INSERT trigger
    # values are included when the adapter's RETURNING output does not
    # include them.
    def _batch_import_store_receipt(receipt, index, primary_key_column, results)
      r = receipt.dup
      r[:source_index] = index
      if primary_key_column && r[primary_key_column]
        found = where(primary_key_column=>r[primary_key_column]).first
        r = found.merge(:source_index=>index) if found
      end
      results << r
    end

    # Add RETURNING if the statement does not already have one.
    def _batch_import_returning_sql(sql, returning)
      return sql if sql =~ / RETURNING /i
      if returning.nil? || returning == [true] || returning.empty?
        "#{sql} RETURNING *"
      else
        "#{sql} RETURNING #{returning.map{|c| db.literal(c)}.join(', ')}"
      end
    end

    # The table's single primary key column, when it can be determined.
    def _batch_import_primary_key
      table = first_source_table
      return unless table
      begin
        schema = db.schema(table)
      rescue Sequel::Error
        return
      end
      pks = schema.map{|c, info| c if info[:primary_key]}.compact
      pks.first if pks.length == 1
    end

    # Replay rows against existing rows selected by :match_columns.  Update
    # only when the incoming revision is higher, and report each row's
    # action (:updated, :existing, or :missing).
    def _batch_import_replay(rows, opts, results)
      match_columns = Array(opts[:match_columns] || :source_row)
      revision_column = opts[:revision_column] || :revision
      returning = opts[:returning]

      rows.each_with_index do |row, index|
        match = match_columns.each_with_object({}) do |c, h|
          h[c] = row[c]
        end
        existing = where(match).first
        if existing.nil?
          results << {:source_index=>index, :action=>:missing}
          next
        end

        if row[revision_column] && existing[revision_column] &&
            row[revision_column] > existing[revision_column]
          update_row = row.reject{|k, _| match_columns.include?(k)}
          update_ds = where(match)
          update_ds = update_ds.returning if returning || supports_returning?(:insert)
          changed = update_ds.update(update_row)
          receipt = if changed.is_a?(Hash)
            changed.dup
          elsif changed.is_a?(Array) && changed.first.is_a?(Hash)
            changed.first.dup
          else
            where(match).first || existing.merge(update_row)
          end
          receipt[:source_index] = index
          receipt[:action] = :updated
          results << receipt
        else
          receipt = existing.dup
          receipt[:source_index] = index
          receipt[:action] = :existing
          results << receipt
        end
      end
      results
    end
  end

  Dataset.register_extension(:batch_import, BatchImport)
end
