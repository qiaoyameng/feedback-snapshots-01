# frozen-string-literal: true

# Minimal `sqlite3` gem API surface, backed by the system `sqlite3` CLI.
#
# This file exists only so the acceptance scenario can run in an offline
# environment that has the sqlite3 command-line tool but not the sqlite3 Ruby
# gem. It implements just enough of the driver interface that Sequel's real
# `Sequel::SQLite::Database` adapter can generate and execute its normal
# literal SQL against a real SQLite engine. When the real sqlite3 gem is
# installed, the acceptance runner loads the gem instead of this shim.
#
# Every call spawns a short-lived `sqlite3` process against the same database
# file, so each query runs on a fresh SQLite connection and committed data is
# visible across connections -- exactly what the cross-connection resume check
# needs.

require 'json'
require 'open3'

module SQLite3
  # Pretend to be a modern gem so Sequel enables extended result codes.
  VERSION = '2.1.0'.freeze

  class Exception < RuntimeError
    attr_reader :code

    def initialize(message, code = nil)
      super(message)
      @code = code
    end
  end

  class ResultSet
    attr_reader :columns, :types, :rows

    def initialize(columns, types, rows)
      @columns = columns
      @types = types
      @rows = rows
    end

    def each
      return enum_for(:each) unless block_given?

      @rows.each { |row| yield row }
    end
  end

  class Database
    attr_accessor :extended_result_codes
    attr_reader :prepared_statements

    # Sequel's SQLite adapter wraps the result in single quotes itself
    # (`sql << "'" << SQLite3::Database.quote(v) << "'"`), so this returns the
    # escaped inner string without surrounding quotes, matching the driver
    # contract Sequel 5.110 relies on.
    def self.quote(value)
      return 'NULL' if value.nil?

      value.to_s.gsub("'", "''")
    end

    def initialize(database, _options = {})
      @database = database.to_s
      @extended_result_codes = false
      @prepared_statements = {}
      @last_rowid = nil
      @last_changes = 0
      @cli = ENV.fetch('SQLITE3_CLI', '/usr/bin/sqlite3')
    end

    def busy_timeout(_milliseconds)
      0
    end

    def close
      nil
    end

    def create_function(*_arguments, &_block)
      nil
    end

    # Sequel's select path: `conn.query(sql, args) { |result| ... }`.
    def query(sql, _bind_variables = {})
      columns, types, rows = run_json_query(sql)
      result = ResultSet.new(columns, types, rows)
      yield result if block_given?
      result
    end

    # Sequel's insert path calls `conn.execute(sql, args)` and then
    # `conn.last_insert_row_id` on the same connection object.
    def execute(sql, _bind_variables = {})
      output = run_csv("#{without_trailing_semicolon(sql)}; SELECT last_insert_rowid()")
      @last_rowid = output.to_s.lines.last.to_s.strip.to_i
      nil
    end

    # Sequel's update/DDL-pragma path. UPDATE/DELETE/INSERT need the change
    # count; pragmas and DDL do not.
    def execute_batch(sql, _bind_variables = {})
      if sql =~ /\A\s*(UPDATE|DELETE|INSERT|REPLACE)\b/i
        output = run_csv("#{without_trailing_semicolon(sql)}; SELECT changes()")
        @last_changes = output.to_s.lines.last.to_s.strip.to_i
      else
        run_json(sql)
        @last_changes = 0
      end
      nil
    end

    def changes
      @last_changes
    end

    def last_insert_row_id
      @last_rowid
    end

    def prepare(_sql)
      raise SQLite3::Exception, 'prepared statements are not supported by the CLI driver shim'
    end

    private

    def run_json_query(sql)
      stdout = run_json(sql)
      data = stdout.empty? ? [] : JSON.parse(stdout)
      unless data.is_a?(Array) && data.all? { |entry| entry.is_a?(Hash) }
        raise SQLite3::Exception, "unexpected sqlite3 JSON output: #{stdout.inspect}"
      end

      # JSON mode names every result column; native JSON numbers already carry
      # the correct Ruby type (Integer/Float/nil/String), so no declared-type
      # conversion procs are needed.
      columns = data.each_with_object([]) do |row, acc|
        row.each_key { |name| acc << name unless acc.include?(name) }
      end
      types = Array.new(columns.length, nil)
      rows = data.map { |row| columns.map { |name| row.fetch(name, nil) } }
      [columns, types, rows]
    rescue JSON::ParserError => e
      raise SQLite3::Exception, "could not parse sqlite3 JSON output: #{e.message}"
    end

    def run_json(sql)
      run_cli!(['-json', @database, sql])
    end

    def run_csv(sql)
      run_cli!(['-csv', '-noheader', @database, sql])
    end

    def run_cli!(argv)
      stdout, stderr, status = Open3.capture3(@cli, *argv)
      unless status.success?
        message = stderr.to_s.strip
        raise SQLite3::Exception, message.empty? ? "sqlite3 CLI failed (#{status.exitstatus})" : message
      end

      stdout
    end

    def without_trailing_semicolon(sql)
      sql.to_s.sub(/;\s*\z/, '')
    end
  end
end
