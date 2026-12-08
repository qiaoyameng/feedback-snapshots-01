# frozen-string-literal: true

# Executes acceptance queries against a real SQLite file through Sequel.
#
# The point of this file is that the rehearsal never re-types SQL for the
# evidence.  The statement the acceptance report quotes is the statement
# Sequel handed to SQLite, and the "which database was read" answer comes
# from SQLite itself:
#
# * SQLITE_AUTH events name the schema (main, compat, hist_r1, ...) of
#   every table the statement touched, including tables reached through
#   flattened views;
# * the VDBE cursor openings (EXPLAIN OpenRead/OpenWrite) carry the schema
#   index in p3, which maps onto PRAGMA database_list;
# * PRAGMA database_list maps schema names to physical files.
require 'sequel'
require 'digest'

module Acceptance
  class DbExec
    attr_reader :path, :root

    def initialize(root, path, readonly: false, max_connections: 1)
      @root = File.expand_path(root)
      @path = File.expand_path(path)
      @db = Sequel.sqlite(@path, readonly: readonly, max_connections: max_connections)
      @sql_log = []
      collector = Object.new
      collector.define_singleton_method(:info) { |message| @sql_log << message }
      collector.define_singleton_method(:warn) { |message| @sql_log << message }
      collector.define_singleton_method(:error) { |message| @sql_log << message }
      collector.instance_variable_set(:@sql_log, @sql_log)
      @db.loggers = [collector]
    end

    def db
      @db
    end

    def close
      # sqlite3 1.3.13 can leave a statement unfinalized when a trigger used
      # RAISE(ABORT); retry around GC so one refused statement does not abort
      # the rehearsal.
      5.times do
        begin
          @db.disconnect
          return true
        rescue StandardError
          GC.start
          sleep 0.05
        end
      end
      false
    end

    def run(sql, *bind)
      @db.fetch(sql, *bind).all
      nil
    end

    def fetch(sql, *bind)
      @db.fetch(sql, *bind).all
    end

    def get(sql, *bind)
      row = fetch(sql, *bind).first
      row && row.values.first
    end

    def sql_log
      @sql_log.dup
    end

    def clear_sql_log
      @sql_log.clear
    end

    # Run one statement and return everything needed to say where it read
    # from.  `sql` must be a SELECT/EXPLAIN-able statement.
    def witness(sql, *bind)
      db_list = database_list
      auth = auth_events(sql, *bind)
      vdbe = vdbe_rows(sql, *bind)
      rows = fetch(sql, *bind)

      reads = vdbe.select { |row| %w[OpenRead OpenWrite].include?(row[:opcode]) }
      {
        sql: sql,
        binds: bind,
        rows: rows,
        database_list: db_list,
        authorizer: auth,
        authorizer_schemas: auth.map { |event| event[:schema] }.compact.uniq,
        vdbe_reads: reads,
        vdbe_schemas: reads.map { |row| row[:schema] }.compact.uniq,
        vdbe_files: reads.map { |row| row[:schema_file] }.compact.uniq,
      }
    end

    def auth_events(sql, *bind)
      events = []
      @db.synchronize do |conn|
        previous = conn.authorizer
        conn.authorizer = proc { |action, p1, p2, dbname, trigger|
          events << {
            action: action,
            object: p1,
            column: p2,
            schema: dbname,
            trigger: trigger,
          }
          0
        }
        fetch(sql, *bind)
      ensure
        conn.authorizer = previous
      end
      events
    end

    def vdbe_rows(sql, *bind)
      schema = database_list
      fetch("EXPLAIN #{sql}", *bind).map { |row|
        p3 = row[:p3]
        entry = p3.is_a?(Integer) ? schema.find { |item| item[:seq] == p3 } : nil
        {
          addr: row[:addr],
          opcode: row[:opcode],
          p1: row[:p1],
          p2: row[:p2],
          p3: p3,
          p4: row[:p4],
          p5: row[:p5],
          schema: entry && entry[:name],
          schema_file: entry && entry[:file],
        }
      }
    end

    def database_list
      fetch('PRAGMA database_list')
    end

    def database_file(name)
      row = database_list.find { |entry| entry[:name] == name.to_s }
      row && row[:file]
    end

    def attach(name, file)
      @db.run("ATTACH DATABASE #{literal(file)} AS #{literal(Sequel.identifier(name))}")
    end

    def detach(name)
      @db.run("DETACH DATABASE #{literal(Sequel.identifier(name))}")
    end

    def objects
      fetch(<<~SQL)
        SELECT type, name, tbl_name, sql
        FROM sqlite_master
        WHERE name NOT LIKE 'sqlite_%'
        ORDER BY type, name
      SQL
    end

    def object_names(type = nil)
      sql = 'SELECT name FROM sqlite_master WHERE name NOT LIKE ?'
      bind = ['sqlite_%']
      if type
        sql += ' AND type = ?'
        bind << type
      end
      sql += ' ORDER BY name'
      fetch(sql, *bind).map { |row| row[:name] }
    end

    def view_sql(name)
      row = fetch('SELECT sql FROM sqlite_master WHERE type = ? AND name = ?', 'view', name).first
      row && row[:sql]
    end

    def table_exists?(name)
      !fetch('SELECT name FROM sqlite_master WHERE type = ? AND name = ?', 'table', name).empty?
    end

    def view_exists?(name)
      !fetch('SELECT name FROM sqlite_master WHERE type = ? AND name = ?', 'view', name).empty?
    end

    def columns(table)
      fetch('PRAGMA table_info(%s)' % literal(Sequel.identifier(table))).map { |row| row[:name] }
    end

    def count(table)
      get("SELECT COUNT(*) AS n FROM #{literal(Sequel.identifier(table))}")
    end

    def rows(table, order = nil)
      sql = "SELECT * FROM #{literal(Sequel.identifier(table))}"
      sql += " ORDER BY #{order}" if order
      fetch(sql)
    end

    def literal(value)
      @db.literal(value)
    end

    def file_digest(file = @path)
      file = File.expand_path(file)
      {
        path: file,
        exists: File.exist?(file),
        size: File.exist?(file) ? File.size(file) : nil,
        sha256: File.exist?(file) ? Digest::SHA256.file(file).hexdigest : nil,
      }
    end
  end
end
