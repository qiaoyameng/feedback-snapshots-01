# frozen-string-literal: true
#
# Minimal `sqlite3` gem compatible driver backed by the system SQLite library
# through Ruby's Fiddle C extension.
#
# This exists so the reliable-notification acceptance harness and its spec can
# run against a REAL SQLite database in the offline GSB environment, where the
# `sqlite3` Ruby gem is not installed and Ruby 4.0 ships Fiddle only as a
# bundled gem that the pinned minitest bundle does not activate.
#
# It implements only the API surface used by Sequel's sqlite adapter
# (lib/sequel/adapters/sqlite.rb + adapters/shared/sqlite.rb) and by the
# reliable_notifications harness:
#
#   SQLite3::VERSION
#   SQLite3::Exception (with #code)
#   SQLite3::Database.new(path, opts)
#   SQLite3::Database.quote(value)
#   #busy_timeout #extended_result_codes= #execute #execute_batch #query
#   #prepare #last_insert_row_id #changes #close #create_function
#   SQLite3::Statement (as returned by #prepare) with #execute/#execute!
#   and ResultSet-like objects responding to #columns/#types/#each.
#
# When the real sqlite3 gem is available, the bootstrap in
# `sqlite_shim_bootstrap.rb` requires it instead of this file.

module SQLite3
  VERSION = '1.5.0'.freeze

  class Exception < StandardError
    attr_reader :code

    def initialize(message, code = nil)
      super(message)
      @code = code
    end
  end

  module Native
    OK = 0
    ROW = 100
    DONE = 101

    SQLITE_OPEN_READONLY = 0x00000001
    SQLITE_OPEN_READWRITE = 0x00000002
    SQLITE_OPEN_CREATE = 0x00000004

    DT_INTEGER = 1
    DT_FLOAT = 2
    DT_TEXT = 3
    DT_BLOB = 4
    DT_NULL = 5

    def self.fiddle
      return @fiddle if @fiddle
      if defined?(Fiddle::Handle)
        @fiddle = Fiddle
        install_fiddle_accessors(Fiddle)
        return @fiddle
      end

      require 'rbconfig'
      require 'rubygems' rescue nil

      # Prefer loading the already-built Fiddle native extension directly. Under
      # the pinned Ruby 4.0 runtime Fiddle is a bundled gem that the minitest
      # Gemfile does not activate, so `require 'fiddle'` is intercepted.
      prefix = RbConfig::CONFIG['prefix']
      arch = RbConfig::CONFIG['arch']
      patterns = [
        File.join(prefix, 'lib/ruby/gems/*/extensions', arch, '*', 'fiddle-*', 'fiddle.bundle'),
        File.join(prefix, 'lib/ruby/gems/*/extensions', '*', '*', 'fiddle-*', 'fiddle.bundle'),
        File.join(prefix, 'lib/ruby/gems/*/gems', 'fiddle-*', 'lib', 'fiddle.bundle')
      ]
      ext = patterns.lazy.map { |pattern| Dir.glob(pattern) }.reject(&:empty?).first&.first
      if ext && File.exist?(ext)
        require File.expand_path(ext)
        @fiddle = Fiddle if defined?(Fiddle::Handle)
      end

      unless @fiddle
        begin
          require 'fiddle'
          @fiddle = Fiddle if defined?(Fiddle::Handle)
        rescue LoadError
          nil
        end
      end
      raise LoadError, 'sqlite3 shim could not load the Fiddle extension' unless @fiddle
      install_fiddle_accessors(@fiddle)
      @fiddle
    end

    # The C extension's Function#call invokes Fiddle.last_error= after every
    # call; that accessor is normally defined by lib/fiddle.rb. Provide the same
    # thread-local accessors when only the native extension was loaded.
    def self.install_fiddle_accessors(fiddle)
      return if fiddle.respond_to?(:last_error=)

      fiddle.module_eval do
        def self.last_error
          Thread.current[:__FIDDLE_LAST_ERROR__]
        end

        def self.last_error=(error)
          Thread.current[:__DL2_LAST_ERROR__] = error
          Thread.current[:__FIDDLE_LAST_ERROR__] = error
        end
      end
    end

    F = fiddle

    def self.handle
      @handle ||= begin
        F::Handle.new('libsqlite3.dylib')
      rescue F::DLError
        F::Handle.new('/usr/lib/libsqlite3.dylib')
      end
    end

    T = F::Types
    VOIDP = T::VOIDP
    INT = T::INT
    INT64 = T::LONG_LONG
    DOUBLE = T::DOUBLE

    def self.bind(name, arg_types, ret_type)
      F::Function.new(handle[name], arg_types, ret_type)
    end

    OPEN_V2 = bind('sqlite3_open_v2', [VOIDP, VOIDP, INT, VOIDP], INT)
    CLOSE = bind('sqlite3_close_v2', [VOIDP], INT)
    BUSY_TIMEOUT = bind('sqlite3_busy_timeout', [VOIDP, INT], INT)
    EXTENDED_RESULT_CODES = bind('sqlite3_extended_result_codes', [VOIDP, INT], INT)
    EXTENDED_ERRCODE = bind('sqlite3_extended_errcode', [VOIDP], INT)
    EXEC = bind('sqlite3_exec', [VOIDP, VOIDP, VOIDP, VOIDP, VOIDP], INT)
    PREPARE_V2 = bind('sqlite3_prepare_v2', [VOIDP, VOIDP, INT, VOIDP, VOIDP], INT)
    STEP = bind('sqlite3_step', [VOIDP], INT)
    RESET = bind('sqlite3_reset', [VOIDP], INT)
    CLEAR_BINDINGS = bind('sqlite3_clear_bindings', [VOIDP], INT)
    FINALIZE = bind('sqlite3_finalize', [VOIDP], INT)
    BIND_NULL = bind('sqlite3_bind_null', [VOIDP, INT], INT)
    BIND_INT64 = bind('sqlite3_bind_int64', [VOIDP, INT, INT64], INT)
    BIND_DOUBLE = bind('sqlite3_bind_double', [VOIDP, INT, DOUBLE], INT)
    BIND_TEXT = bind('sqlite3_bind_text', [VOIDP, INT, VOIDP, INT, VOIDP], INT)
    BIND_BLOB = bind('sqlite3_bind_blob', [VOIDP, INT, VOIDP, INT, VOIDP], INT)
    BIND_PARAMETER_INDEX = bind('sqlite3_bind_parameter_index', [VOIDP, VOIDP], INT)
    COLUMN_COUNT = bind('sqlite3_column_count', [VOIDP], INT)
    COLUMN_NAME = bind('sqlite3_column_name', [VOIDP, INT], VOIDP)
    COLUMN_DECLTYPE = bind('sqlite3_column_decltype', [VOIDP, INT], VOIDP)
    COLUMN_TYPE = bind('sqlite3_column_type', [VOIDP, INT], INT)
    COLUMN_INT64 = bind('sqlite3_column_int64', [VOIDP, INT], INT64)
    COLUMN_DOUBLE = bind('sqlite3_column_double', [VOIDP, INT], DOUBLE)
    COLUMN_TEXT = bind('sqlite3_column_text', [VOIDP, INT], VOIDP)
    COLUMN_BLOB = bind('sqlite3_column_blob', [VOIDP, INT], VOIDP)
    COLUMN_BYTES = bind('sqlite3_column_bytes', [VOIDP, INT], INT)
    LAST_INSERT_ROWID = bind('sqlite3_last_insert_rowid', [VOIDP], INT64)
    CHANGES = bind('sqlite3_changes', [VOIDP], INT)
    ERRMSG = bind('sqlite3_errmsg', [VOIDP], VOIDP)
    FREE = bind('sqlite3_free', [VOIDP], T::VOID)

    def self.ptr_from_out(storage)
      address = storage[0, F::SIZEOF_VOIDP].unpack1('J')
      F::Pointer.new(address)
    end

    def self.errmsg(db_ptr)
      ERRMSG.call(db_ptr)
    end
  end

  # A prepared statement and its result rows.
  class Statement
    attr_reader :sql

    def initialize(database, sql)
      @database = database
      @db = database.native_ptr
      @sql = sql
      storage = Fiddle::Pointer.malloc(Fiddle::SIZEOF_VOIDP)
      rc = Native::PREPARE_V2.call(@db, sql.to_s, -1, storage, nil)
      if rc != Native::OK
        message = Native.errmsg(@db)
        raise SQLite3::Exception.new("sqlite3_prepare_v2 failed (#{rc}): #{message} :: #{truncate_sql(sql)}", rc)
      end
      @stmt = Native.ptr_from_out(storage)
      @closed = false
      @buffers = []
    end

    def native_ptr
      @stmt
    end

    def bind(bind_vars)
      return unless bind_vars

      if bind_vars.is_a?(Hash)
        bind_vars.each do |key, value|
          name = key.to_s
          unless name.start_with?(':', '@', '$')
            name = ":#{name}"
          end
          index = Native::BIND_PARAMETER_INDEX.call(@stmt, name)
          bind_one(index, value) if index > 0
        end
      elsif bind_vars.is_a?(Array)
        bind_vars.each_with_index { |value, index| bind_one(index + 1, value) }
      end
      self
    end

    def bind_one(index, value)
      rc = case value
           when nil
             Native::BIND_NULL.call(@stmt, index)
           when true
             Native::BIND_INT64.call(@stmt, index, 1)
           when false
             Native::BIND_INT64.call(@stmt, index, 0)
           when Integer
             Native::BIND_INT64.call(@stmt, index, value)
           when Float
             Native::BIND_DOUBLE.call(@stmt, index, value)
           when String
             buffer = Fiddle::Pointer.malloc(value.bytesize + 1)
             buffer.write_string(value.to_s)
             @buffers << buffer
             Native::BIND_TEXT.call(@stmt, index, buffer, value.bytesize, nil)
           when Sequel::SQL::Blob
             bytes = value.to_s
             buffer = Fiddle::Pointer.malloc(bytes.bytesize + 1)
             buffer.write_string(bytes)
             @buffers << buffer
             Native::BIND_BLOB.call(@stmt, index, buffer, bytes.bytesize, nil)
           when Time, Date, DateTime
             bind_one(index, value.to_s)
           when BigDecimal
             bind_one(index, value.to_s)
           else
             buffer = Fiddle::Pointer.malloc(value.to_s.bytesize + 1)
             buffer.write_string(value.to_s)
             @buffers << buffer
             Native::BIND_TEXT.call(@stmt, index, buffer, value.to_s.bytesize, nil)
           end
      raise SQLite3::Exception.new("sqlite3 bind failed at #{index}: #{Native.errmsg(@db)}", rc) if rc != Native::OK
    end

    def step
      Native::STEP.call(@stmt)
    end

    def step_to_done
      loop do
        rc = step
        return rc if rc == Native::DONE
        if rc != Native::ROW
          raise SQLite3::Exception.new("sqlite3_step failed (#{rc}): #{Native.errmsg(@db)} :: #{truncate_sql(@sql)}", rc)
        end
      end
    end

    def each_row
      return enum_for(:each_row) unless block_given?

      loop do
        rc = step
        break if rc == Native::DONE
        if rc != Native::ROW
          raise SQLite3::Exception.new("sqlite3_step failed (#{rc}): #{Native.errmsg(@db)} :: #{truncate_sql(@sql)}", rc)
        end
        yield row_values
      end
      self
    end

    def row_values
      count = Native::COLUMN_COUNT.call(@stmt)
      Array.new(count) do |index|
        case Native::COLUMN_TYPE.call(@stmt, index)
        when Native::DT_INTEGER
          Native::COLUMN_INT64.call(@stmt, index)
        when Native::DT_FLOAT
          Native::COLUMN_DOUBLE.call(@stmt, index)
        when Native::DT_TEXT
          pointer = Native::COLUMN_TEXT.call(@stmt, index)
          pointer.null? ? nil : pointer.to_s.force_encoding(Encoding::UTF_8)
        when Native::DT_BLOB
          pointer = Native::COLUMN_BLOB.call(@stmt, index)
          length = Native::COLUMN_BYTES.call(@stmt, index)
          pointer.null? ? nil : pointer.to_s(length)
        when Native::DT_NULL
          nil
        else
          nil
        end
      end
    end

    def columns
      count = Native::COLUMN_COUNT.call(@stmt)
      Array.new(count) { |index| Native::COLUMN_NAME.call(@stmt, index).to_s }
    end

    def types
      count = Native::COLUMN_COUNT.call(@stmt)
      Array.new(count) do |index|
        pointer = Native::COLUMN_DECLTYPE.call(@stmt, index)
        pointer.nil? || pointer.null? ? nil : pointer.to_s
      end
    end
    # API compatible with the sqlite3 gem PreparedStatement used by Sequel.
    def execute(bind_vars = nil, &block)
      bind(bind_vars)
      result = ResultSet.new(self)
      if block_given?
        yield result
        result.close
      else
        result.each { }
      end
      result
    end

    def execute!(bind_vars = nil)
      bind(bind_vars)
      step_to_done
      self
    end

    def clear_bindings!
      Native::CLEAR_BINDINGS.call(@stmt)
      @buffers.clear
      self
    end

    def reset
      Native::RESET.call(@stmt)
      self
    end

    def close
      return if @closed
      @closed = true
      Native::FINALIZE.call(@stmt)
      @buffers.clear
    end

    private

    def truncate_sql(sql)
      sql.to_s.gsub(/\s+/, ' ')[0, 160]
    end
  end

  # Result set yielded to Sequel's sqlite Dataset#fetch_rows block.
  class ResultSet
    def initialize(statement)
      @statement = statement
      @closed = false
    end

    def columns
      @statement.columns
    end

    def types
      @statement.types
    end

    def each(&block)
      @statement.each_row(&block)
    end

    def close
      return if @closed
      @closed = true
      @statement.close
    end
  end

  class Database
    attr_reader :prepared_statements

    # Sequel's sqlite Dataset#literal_string_append adds the surrounding SQL
    # quotes itself (`'` << Database.quote(v) << `'`), so this returns the
    # escaped string body rather than a fully quoted literal.
    def self.quote(value)
      case value
      when nil
        ''
      when true
        '1'
      when false
        '0'
      when Numeric
        value.to_s
      else
        value.to_s.gsub("'", "''")
      end
    end

    def initialize(path, options = {})
      @path = path.to_s
      flags = Native::SQLITE_OPEN_READWRITE | Native::SQLITE_OPEN_CREATE
      flags |= Native::SQLITE_OPEN_READONLY if options[:readonly] || options['readonly']

      storage = Fiddle::Pointer.malloc(Fiddle::SIZEOF_VOIDP)
      rc = Native::OPEN_V2.call(@path, storage, flags, nil)
      if rc != Native::OK
        message = begin
          Native::ERRMSG.call(Native.ptr_from_out(storage)).to_s
        rescue StandardError
          'open failed'
        end
        raise SQLite3::Exception.new("could not open SQLite database #{@path.inspect} (#{rc}): #{message}", rc)
      end
      @db = Native.ptr_from_out(storage)
      @closed = false
      @prepared_statements = {}
      busy_timeout(options.fetch(:timeout, 5000))
      self.extended_result_codes = true if options[:extended_result_codes] || options['extended_result_codes']
    end

    def native_ptr
      @db
    end

    def busy_timeout(milliseconds)
      Native::BUSY_TIMEOUT.call(@db, milliseconds.to_i)
      self
    end

    def extended_result_codes=(enabled)
      Native::EXTENDED_RESULT_CODES.call(@db, enabled ? 1 : 0)
      @extended_result_codes = !!enabled
    end

    def extended_result_codes?
      @extended_result_codes
    end

    def execute_batch(sql, bind_vars = nil)
      if bind_vars && !bind_vars.empty?
        statement = Statement.new(self, sql)
        begin
          statement.bind(bind_vars)
          statement.step_to_done
        ensure
          statement.close
        end
      else
        err_storage = Fiddle::Pointer.malloc(Fiddle::SIZEOF_VOIDP)
        rc = Native::EXEC.call(@db, sql.to_s, nil, nil, err_storage)
        if rc != Native::OK
          err_ptr = Native.ptr_from_out(err_storage)
          message = err_ptr.null? ? Native.errmsg(@db) : err_ptr.to_s
          unless err_ptr.null?
            Native::FREE.call(err_ptr)
          end
          raise SQLite3::Exception.new("sqlite3_exec failed (#{rc}): #{message} :: #{sql.to_s.gsub(/\s+/, ' ')[0, 160]}", Native::EXTENDED_ERRCODE.call(@db))
        end
      end
      self
    end

    def execute(sql, bind_vars = nil, &block)
      statement = Statement.new(self, sql)
      statement.bind(bind_vars)
      if block_given?
        result = ResultSet.new(statement)
        yield result
        result.close
        return result
      end
      rows = []
      statement.each_row { |row| rows << row }
      statement.close
      rows
    rescue StandardError
      statement&.close
      raise
    end

    def query(sql, bind_vars = nil, &block)
      statement = Statement.new(self, sql)
      statement.bind(bind_vars)
      result = ResultSet.new(statement)
      if block_given?
        begin
          yield result
        ensure
          result.close
        end
      else
        result.each { }
        result.close
      end
      result
    rescue StandardError
      statement&.close
      raise
    end

    def prepare(sql)
      Statement.new(self, sql)
    end

    def last_insert_row_id
      Native::LAST_INSERT_ROWID.call(@db)
    end

    def changes
      Native::CHANGES.call(@db)
    end

    def create_function(_name, _arity, &_block)
      raise NotImplementedError, 'the fiddle-backed SQLite3 shim does not implement create_function'
    end

    def close
      return if @closed
      @closed = true
      @prepared_statements.each_value { |entry| entry.first.close rescue nil }
      @prepared_statements.clear
      Native::CLOSE.call(@db)
    end

    def closed?
      @closed
    end
  end
end
