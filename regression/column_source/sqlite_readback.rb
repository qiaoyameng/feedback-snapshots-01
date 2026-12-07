# frozen_string_literal: true

module ColumnSourceRegression
  # Executes SQL against a real SQLite database file and reads the catalog.
  #
  # The regression's system under test is the Sequel Dataset: every query is
  # rendered with `Dataset#sql` and that exact text is handed to the real
  # SQLite engine here. The default backend shells out to the `sqlite3` CLI
  # (JSON mode), which is present on the macOS grading image and needs no
  # Ruby driver gem. The gateway intentionally has no Sequel dependency so
  # the read-back is an independent oracle for the generated SQL.
  class SqliteGateway
    CLI_CANDIDATES = [
      ENV["SQLITE3_BIN"],
      "sqlite3",
      "/usr/bin/sqlite3",
      "/opt/homebrew/bin/sqlite3",
      "/usr/local/bin/sqlite3"
    ].compact.uniq.freeze

    class SqliteError < StandardError; end

    attr_reader :db_path, :cli_path, :sqlite_version

    def initialize(db_path:, cli_path: nil)
      @db_path = db_path
      @cli_path = cli_path || find_cli!
      version_out, _err, status = run_cli("-version")
      @sqlite_version = version_out.to_s.strip
      unless status.success?
        raise SqliteError, "sqlite3 CLI at #{@cli_path} is not executable: #{version_out}"
      end
    end

    def self.create_database_file!(dir:)
      FileUtils.mkdir_p(dir)
      path = File.join(dir, "daily_settlement_column_source.sqlite3")
      File.delete(path) if File.exist?(path)
      path
    end

    # Run one or more SQL statements (DDL/DML) via stdin.
    def execute_batch(sql)
      _out, err, status = run_cli(@db_path, stdin_data: sql)
      unless status.success?
        raise SqliteError, "sqlite3 batch failed (#{status.exitstatus}): #{err}\nSQL:\n#{sql}"
      end
      true
    end

    # Run a SELECT and return an array of string-keyed hashes (JSON rows).
    def query(sql)
      out, err, status = run_cli("-json", @db_path, sql)
      unless status.success?
        raise SqliteError, "sqlite3 query failed (#{status.exitstatus}): #{err}\nSQL:\n#{sql}"
      end
      rows = JSON.parse(out.empty? ? "[]" : out)
      rows
    rescue JSON::ParserError => e
      raise SqliteError, "could not parse sqlite3 -json output: #{e.message}\nOutput:\n#{out[0, 500]}\nSQL:\n#{sql}"
    end

    # Public columns of a table or view, via SQLite's own catalog pragma.
    def columns(relation)
      query("PRAGMA table_info(#{quote_identifier(relation)})").map do |row|
        { "cid" => row["cid"], "name" => row["name"], "type" => row["type"],
          "notnull" => row["notnull"], "pk" => row["pk"] }
      end
    end

    # "table" / "view" / nil, read from sqlite_master.
    def relation_kind(relation)
      rows = query(
        "SELECT type FROM sqlite_master WHERE name = #{quote_literal(relation)}"
      )
      rows.empty? ? nil : rows.first["type"]
    end

    # The stored view definition. The dictionary evidence pack in the
    # regression deliberately does NOT use this for deployed views; the
    # harness uses it only for the explicit "missing evidence" control.
    def view_definition(relation)
      rows = query(
        "SELECT sql FROM sqlite_master WHERE type = 'view' AND name = #{quote_literal(relation)}"
      )
      rows.empty? ? nil : rows.first["sql"]
    end

    def quote_identifier(name)
      "`#{name.to_s.gsub('`', '``')}`"
    end

    def quote_literal(value)
      "'#{value.to_s.gsub("'", "''")}'"
    end

    private

    def find_cli!
      CLI_CANDIDATES.each do |candidate|
        _out, _err, status = run_cli_at(candidate, "-version")
        return candidate if status.success?
      end
      raise SqliteError,
            "no sqlite3 CLI found (tried #{CLI_CANDIDATES.inspect}); install sqlite3 or set SQLITE3_BIN"
    end

    # Run the configured CLI with +arguments+; returns [stdout, stderr, Process::Status].
    def run_cli(*arguments, stdin_data: nil)
      run_cli_at(@cli_path, *arguments, stdin_data: stdin_data)
    end

    def run_cli_at(command, *arguments, stdin_data: nil)
      out, err, third = Open3.capture3(command, *arguments, stdin_data: stdin_data)
      # Ruby 4 returns Process::Status directly; older Ruby returns a WaitThread.
      status = third.is_a?(Process::Status) ? third : third.value
      [out, err, status]
    end
  end
end
