# frozen_string_literal: true

# Minimal ruby-sqlite3 load shim.
#
# This workspace pins a minitest-only bundle and has no network access, so the
# native `sqlite3` gem is not installed. The column-source regression still
# generates SQL through Sequel's real SQLite adapter classes (this shim only
# satisfies the adapter's load-time `require "sqlite3"` and the class-load
# version check / string quoting hook). Every piece of real database work --
# fixture creation, query execution, and catalog read-back -- is performed by
# the actual SQLite engine via the `sqlite3` CLI in
# `sqlite_readback.rb` (or by the real `sqlite3` gem when it is present).
module SQLite3
  # Report a modern enough driver so Sequel enables extended result codes.
  VERSION = "1.7.0"

  class Exception < StandardError; end

  class Database
    # Sequel's SQLite literal appender adds the surrounding single quotes and
    # calls this for the escaped literal body.
    def self.quote(string)
      string.to_s.gsub("'", "''")
    end
  end
end
